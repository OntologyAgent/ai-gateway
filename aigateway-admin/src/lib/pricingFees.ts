/** 平台费与 BYOK 费（V1.2 WP2）：只读管理库 provider_fees；写入走变更文档的 provider_fee.publish。 */

export type FeeRow = {
  id: string;
  version: number;
  provider_id: string;
  provider_name?: string | null;
  name: string;
  fee_type: string;
  basis: string;
  currency: string;
  effective_from: string;
  effective_to?: string | null;
  condition_json: Record<string, unknown>;
  effect_json: Record<string, unknown>;
  charge_to: string;
  stack_group?: string | null;
  note?: string | null;
  created_at?: string;
  change_id?: string | null;
  state: string;
};

export type FeesPayload = { sampled_at: string; fees: FeeRow[] };
export type FeePayload = { sampled_at: string; fee: FeeRow };
export type FeeVersionsPayload = { sampled_at: string; id: string; versions: FeeRow[] };

export const FEE_TYPE_OPTIONS: { value: string; label: string }[] = [
  { value: "platform_fee", label: "平台费" },
  { value: "byok_fee", label: "BYOK 费" },
];
export const FEE_TYPE_LABEL: Record<string, string> = Object.fromEntries(
  FEE_TYPE_OPTIONS.map((item) => [item.value, item.label])
);
export const FEE_BASIS_OPTIONS: { value: string; label: string }[] = [
  { value: "topup_amount", label: "充值金额" },
  { value: "list_cost", label: "推理刊例成本" },
  { value: "byok_cost", label: "BYOK 推理成本" },
  { value: "monthly_subtotal", label: "月小计" },
];
export const FEE_BASIS_LABEL: Record<string, string> = Object.fromEntries(
  FEE_BASIS_OPTIONS.map((item) => [item.value, item.label])
);
export const CHARGE_TO_OPTIONS: { value: string; label: string }[] = [
  { value: "on_top", label: "加在所购金额之上" },
  { value: "credit_balance", label: "从余额 / 积分扣除" },
];
export const CHARGE_TO_LABEL: Record<string, string> = Object.fromEntries(
  CHARGE_TO_OPTIONS.map((item) => [item.value, item.label])
);
export const FEE_PERIOD_OPTIONS: { value: string; label: string }[] = [
  { value: "one_time", label: "一次性" },
  { value: "day", label: "按日" },
  { value: "month", label: "按月" },
  { value: "year", label: "按年" },
];
export const FEE_PERIOD_LABEL: Record<string, string> = Object.fromEntries(
  FEE_PERIOD_OPTIONS.map((item) => [item.value, item.label])
);

export function feeTypeLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return FEE_TYPE_LABEL[value] ?? value;
}

export function feeBasisLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return FEE_BASIS_LABEL[value] ?? value;
}

export function chargeToLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return CHARGE_TO_LABEL[value] ?? value;
}

export function feePeriodLabel(value: string | null | undefined): string {
  if (!value) return "一次性";
  return FEE_PERIOD_LABEL[value] ?? value;
}

/** 费用效果摘要：百分比 / 固定费 / 最低额 / 上限 / 免额 / 周期。 */
export function feeEffectSummary(effect: Record<string, unknown> | null | undefined): string {
  const data = effect ?? {};
  const parts: string[] = [];
  if (data.percentage !== undefined && data.percentage !== null && data.percentage !== "") {
    parts.push(String(data.percentage) + "%");
  }
  if (data.fixed_micros) parts.push("固定 " + String(data.fixed_micros));
  if (data.minimum_micros) parts.push("最低 " + String(data.minimum_micros));
  if (data.maximum_micros !== undefined && data.maximum_micros !== null) parts.push("上限 " + String(data.maximum_micros));
  if (data.waiver_micros) parts.push("免额 " + String(data.waiver_micros));
  parts.push(feePeriodLabel(typeof data.period === "string" ? data.period : "one_time"));
  return parts.join("，") + "（1e-6 原币）";
}

export function defaultFeeConditionJson(): string {
  return JSON.stringify({}, null, 2);
}

export function defaultFeeEffectJson(): string {
  return JSON.stringify({ percentage: "5", period: "one_time" }, null, 2);
}

export function prettyFeeJson(value: Record<string, unknown> | null | undefined): string {
  return JSON.stringify(value ?? {}, null, 2);
}

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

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

export function fetchProviderFees(): Promise<FeesPayload> {
  return call<FeesPayload>("/api/pricing/fees");
}

export function fetchProviderFee(id: string, version?: number): Promise<FeePayload> {
  const query = version === undefined ? "" : `?version=${version}`;
  return call<FeePayload>(`/api/pricing/fees/${encodeURIComponent(id)}${query}`);
}

export function fetchProviderFeeVersions(id: string): Promise<FeeVersionsPayload> {
  return call<FeeVersionsPayload>(`/api/pricing/fees/${encodeURIComponent(id)}/versions`);
}
