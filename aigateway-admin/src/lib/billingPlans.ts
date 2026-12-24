/** 订阅套餐与持有（V1.2 WP4）：目录读 /api/pricing/plans，持有读 /api/pricing/holdings；发布走 billing_plan.publish。 */

import { formatMicrosAmount } from "@/lib/money";

export type PlanRow = {
  id: string;
  version: number;
  provider_id: string;
  provider_name?: string | null;
  product_line: string;
  name: string;
  tier?: string | null;
  currency: string;
  effective_from: string;
  effective_to?: string | null;
  price_json: Record<string, unknown>;
  quotas_json: Record<string, unknown>;
  credit_charge_json: Record<string, unknown>;
  rate_limits_json: Record<string, unknown>;
  overage_json: Record<string, unknown>;
  eligibility_json: Record<string, unknown>;
  note?: string | null;
  created_at?: string;
  change_id?: string | null;
  state: string;
};

export type PlansPayload = { sampled_at: string; plans: PlanRow[] };
export type PlanPayload = { sampled_at: string; plan: PlanRow };
export type PlanVersionsPayload = { sampled_at: string; id: string; versions: PlanRow[] };

export type HoldingRow = {
  id: string;
  provider_id: string;
  plan_id: string;
  plan_version: number;
  provider_account_ref?: string | null;
  starts_at: string;
  ends_at?: string | null;
  paid_amount_micros: number;
  currency: string;
  auto_renew: boolean;
  status: string;
  note?: string | null;
  created_at?: string;
  updated_at?: string;
  plan_name?: string | null;
  plan_tier?: string | null;
  product_line?: string | null;
  effective_state: string;
};

export type HoldingsPayload = { sampled_at: string; holdings: HoldingRow[] };

export const PLAN_CYCLE_LABEL: Record<string, string> = {
  month: "月付",
  quarter: "季付",
  year: "年付",
  one_time: "一次性",
};
export const QUOTA_WINDOW_LABEL: Record<string, string> = {
  "5h": "5 小时",
  week: "周",
  month: "月",
  billing_cycle: "购买周期",
};
export const CHARGE_MODE_LABEL: Record<string, string> = {
  api_price: "按接口价",
  per_call: "按次",
  coefficient: "系数",
};
export const OVERAGE_MODE_LABEL: Record<string, string> = {
  wait: "等待刷新",
  api_pricing: "按量计费",
  credit_pack: "积分包",
  exempt: "豁免",
};
export const HOLDING_STATE_LABEL: Record<string, string> = {
  active: "生效中",
  scheduled: "未开始",
  expired: "已过期",
  cancelled: "已取消",
  invalid: "已失效",
};
export const KEY_ISOLATION_LABEL: Record<string, string> = {
  shared: "共享",
  isolated: "隔离",
};

export function formatPlanMoney(micros: unknown, currency: string): string {
  if (micros === null || micros === undefined || micros === "") return "—";
  const number = Number(micros);
  if (!Number.isFinite(number)) return "—";
  return formatMicrosAmount(number, currency);
}

export function planTierSummary(row: Pick<PlanRow, "product_line" | "tier">): string {
  return row.tier ? row.product_line + " / " + row.tier : row.product_line || "—";
}

export function planPriceSummary(row: Pick<PlanRow, "price_json" | "currency">): string {
  const cfg = row.price_json ?? {};
  const cycle = PLAN_CYCLE_LABEL[String(cfg.cycle ?? "month")] ?? String(cfg.cycle ?? "月付");
  let text = formatPlanMoney(cfg.price_micros, row.currency) + " / " + cycle;
  const terms = cfg.term_prices && typeof cfg.term_prices === "object" ? (cfg.term_prices as Record<string, unknown>) : null;
  if (terms) {
    const parts: string[] = [];
    for (const key of ["month", "quarter", "year"]) {
      if (terms[key] !== undefined) parts.push((PLAN_CYCLE_LABEL[key] ?? key) + " " + formatPlanMoney(terms[key], row.currency));
    }
    if (parts.length > 0) text += "（" + parts.join(" / ") + "）";
  }
  const bg = cfg.buy_get && typeof cfg.buy_get === "object" ? (cfg.buy_get as Record<string, unknown>) : null;
  if (bg) text += " · 买" + String(bg.buy_months ?? "—") + "送" + String(bg.get_months ?? "—");
  return text;
}

export function planPoolsSummary(row: Pick<PlanRow, "quotas_json">): string {
  const cfg = row.quotas_json ?? {};
  const pools = Array.isArray(cfg.pools) ? (cfg.pools as Record<string, unknown>[]) : [];
  if (pools.length === 0) return "—";
  const parts = pools.map((pool) => {
    const window = QUOTA_WINDOW_LABEL[String(pool.window ?? "")] ?? String(pool.window ?? "—");
    return String(pool.id ?? "?") + " " + String(pool.credits ?? 0) + "（" + window + "）";
  });
  const groups = Array.isArray(cfg.model_groups) ? cfg.model_groups.length : 0;
  return parts.join("，") + (groups > 0 ? " · " + groups + " 个模型分组" : "");
}

export function planChargeSummary(row: Pick<PlanRow, "credit_charge_json">): string {
  const cfg = row.credit_charge_json ?? {};
  const mode = CHARGE_MODE_LABEL[String(cfg.mode ?? "api_price")] ?? String(cfg.mode ?? "—");
  const parts = [mode];
  if (cfg.coefficient_cel) parts.push("CEL");
  else if (cfg.coefficient !== undefined) parts.push("×" + String(cfg.coefficient));
  if (cfg.per_call_credits !== undefined) parts.push("每次 " + String(cfg.per_call_credits) + " 积分");
  if (cfg.off_peak_percent !== undefined) parts.push("非高峰 " + String(cfg.off_peak_percent) + "%");
  if (cfg.unconfirmed === true) parts.push("待人工确认");
  return parts.join(" · ");
}

export function planOverageSummary(row: Pick<PlanRow, "overage_json">): string {
  const cfg = row.overage_json ?? {};
  const mode = OVERAGE_MODE_LABEL[String(cfg.mode ?? "wait")] ?? String(cfg.mode ?? "—");
  const parts = [mode];
  if (cfg.discount_percent !== undefined) parts.push(String(cfg.discount_percent) + "%");
  if (cfg.mode === "wait" && cfg.wait_for) parts.push("等待 " + String(cfg.wait_for));
  if (cfg.mode === "credit_pack") parts.push(cfg.credit_packs_allowed === false ? "不允许积分包" : "允许积分包");
  return parts.join(" · ");
}

export function planRateSummary(row: Pick<PlanRow, "rate_limits_json">): string {
  const cfg = row.rate_limits_json ?? {};
  const parts: string[] = [];
  if (cfg.seats !== undefined) parts.push("席位 " + String(cfg.seats));
  if (cfg.max_members !== undefined) parts.push("成员上限 " + String(cfg.max_members));
  if (cfg.requests_per_minute !== undefined) parts.push("每分钟 " + String(cfg.requests_per_minute) + " 次");
  if (cfg.requests_per_5h !== undefined) parts.push("每 5 小时 " + String(cfg.requests_per_5h) + " 次");
  const models = Array.isArray(cfg.allowed_models) ? cfg.allowed_models : [];
  const tools = Array.isArray(cfg.allowed_tools) ? cfg.allowed_tools : [];
  if (models.length > 0) parts.push("模型 " + models.length + " 个");
  if (tools.length > 0) parts.push("工具 " + tools.length + " 个");
  return parts.join("，") || "—";
}

export function planEligibilitySummary(row: Pick<PlanRow, "eligibility_json">): string {
  const cfg = row.eligibility_json ?? {};
  const isolation = KEY_ISOLATION_LABEL[String(cfg.key_isolation ?? "shared")] ?? String(cfg.key_isolation ?? "共享");
  return "密钥" + isolation + (cfg.requires_existing_plan === true ? " · 需已有套餐" : "");
}

export function planTierLabel(row: Pick<HoldingRow, "plan_tier">): string {
  return row.plan_tier || "—";
}

export const PLAN_JSON_DEFAULTS: Record<string, string> = {
  price_json: JSON.stringify({ cycle: "month", price_micros: 0 }, null, 2),
  quotas_json: JSON.stringify({ pools: [{ id: "monthly", credits: 10000, window: "month" }] }, null, 2),
  credit_charge_json: JSON.stringify({ mode: "api_price" }, null, 2),
  rate_limits_json: JSON.stringify({}, null, 2),
  overage_json: JSON.stringify({ mode: "wait", wait_for: "5h" }, null, 2),
  eligibility_json: JSON.stringify({ key_isolation: "shared" }, null, 2),
};

export function prettyPlanJson(value: Record<string, unknown> | null | undefined): string {
  return JSON.stringify(value ?? {}, null, 2);
}

const BASE = import.meta.env?.VITE_ADMIN_API_BASE ?? "";

async function call<T>(url: string): Promise<T> {
  const res = await fetch(BASE + url, { headers: { Accept: "application/json" } });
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

export function fetchBillingPlans(id?: string): Promise<PlansPayload> {
  const query = id ? `?id=${encodeURIComponent(id)}` : "?limit=200";
  return call<PlansPayload>("/api/pricing/plans" + query);
}

/** 按套餐编号精确读取最新版本；不依赖列表分页，读取失败的编号单独上报。 */
export async function fetchLatestBillingPlans(planIds: string[]): Promise<{ plans: PlanRow[]; failedIds: string[] }> {
  const ids = [...new Set(planIds.map((id) => id.trim()).filter(Boolean))];
  const results = await Promise.all(
    ids.map(async (id) => {
      try {
        const payload = await fetchBillingPlans(id);
        let latest: PlanRow | null = null;
        for (const plan of payload.plans ?? []) {
          if (plan.id === id && (latest === null || plan.version > latest.version)) latest = plan;
        }
        return { id, ok: true, latest };
      } catch {
        return { id, ok: false, latest: null };
      }
    }),
  );
  return {
    plans: results.map((item) => item.latest).filter((item): item is PlanRow => item !== null),
    failedIds: results.filter((item) => !item.ok).map((item) => item.id),
  };
}

export function fetchBillingPlan(id: string, version?: number): Promise<PlanPayload> {
  const query = version === undefined ? "" : `?version=${version}`;
  return call<PlanPayload>(`/api/pricing/plans/${encodeURIComponent(id)}${query}`);
}

export function fetchBillingPlanVersions(id: string): Promise<PlanVersionsPayload> {
  return call<PlanVersionsPayload>(`/api/pricing/plans/${encodeURIComponent(id)}/versions`);
}

export function fetchBillingPlanHoldings(): Promise<HoldingsPayload> {
  return call<HoldingsPayload>("/api/pricing/holdings?limit=200");
}
