/** 积分包与积分账本（V1.2 WP3）：目录读 /api/pricing/credit-packs，账本读 /api/pricing/ledger；发布走 credit_pack.publish。 */

export type PackRow = {
  id: string;
  version: number;
  provider_id: string;
  provider_name?: string | null;
  kind: string;
  name: string;
  currency: string;
  effective_from: string;
  effective_to?: string | null;
  price_json: Record<string, unknown>;
  credits_json: Record<string, unknown>;
  validity_json: Record<string, unknown>;
  limits_json: Record<string, unknown>;
  eligibility_json: Record<string, unknown>;
  application_json: Record<string, unknown>;
  refund_json: Record<string, unknown>;
  note?: string | null;
  created_at?: string;
  change_id?: string | null;
  state: string;
};

export type PacksPayload = { sampled_at: string; packs: PackRow[] };
export type PackPayload = { sampled_at: string; pack: PackRow };
export type PackVersionsPayload = { sampled_at: string; id: string; versions: PackRow[] };

export type LedgerEntry = {
  id: number;
  provider_id: string;
  wallet_id: string;
  block_id: string;
  entry_type: string;
  source_kind: string;
  source_id?: string | null;
  source_version?: number | null;
  amount_micros?: number | null;
  credits: number;
  currency: string;
  scope_json: Record<string, unknown>;
  effective_from?: string | null;
  expires_at?: string | null;
  priority?: number | null;
  cost_basis?: string | null;
  created_at?: string;
  created_by?: string | null;
  note?: string | null;
};

export type BalanceRow = {
  provider_id: string;
  wallet_id: string;
  available_credits: number;
  expired_credits: number;
};

export type LedgerPayload = { sampled_at: string; entries: LedgerEntry[]; balances: BalanceRow[] };

export const PACK_KIND_OPTIONS: { value: string; label: string }[] = [
  { value: "pack", label: "固定积分包" },
  { value: "balance_topup", label: "充值余额" },
  { value: "extra_usage", label: "额外用量" },
];
export const PACK_KIND_LABEL: Record<string, string> = Object.fromEntries(
  PACK_KIND_OPTIONS.map((item) => [item.value, item.label])
);
export const LEDGER_ENTRY_LABEL: Record<string, string> = {
  topup: "充值",
  grant: "赠送",
  deduct: "扣减",
  expire: "过期",
  refund: "退款",
  adjust: "调整",
};

export function packKindLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return PACK_KIND_LABEL[value] ?? value;
}

export function ledgerEntryLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return LEDGER_ENTRY_LABEL[value] ?? value;
}

export function packCreditsSummary(row: Pick<PackRow, "credits_json">): string {
  const cfg = row.credits_json ?? {};
  if (cfg.mode === "api_price" || cfg.mode === undefined && cfg.credits === undefined) {
    return "按接口价折算";
  }
  return String(cfg.credits ?? "—") + " 积分";
}

export function packValiditySummary(row: Pick<PackRow, "validity_json">): string {
  const cfg = row.validity_json ?? {};
  if (cfg.never_expires === true) return "永不过期";
  if (cfg.months) return String(cfg.months) + " 个月";
  if (cfg.days) return String(cfg.days) + " 天";
  return "—";
}

export function packLimitsSummary(row: Pick<PackRow, "limits_json">): string {
  const cfg = row.limits_json ?? {};
  const parts: string[] = [];
  if (cfg.min_amount_micros !== undefined) parts.push("单次最低 " + String(cfg.min_amount_micros));
  if (cfg.max_amount_micros !== undefined) parts.push("单次最高 " + String(cfg.max_amount_micros));
  if (cfg.daily_amount_limit_micros !== undefined) parts.push("每日上限 " + String(cfg.daily_amount_limit_micros));
  if (cfg.balance_cap_micros !== undefined) parts.push("余额上限 " + String(cfg.balance_cap_micros));
  if (cfg.max_purchases_per_day !== undefined) parts.push("每日 " + String(cfg.max_purchases_per_day) + " 次");
  if (cfg.max_purchases_per_month !== undefined) parts.push("每月 " + String(cfg.max_purchases_per_month) + " 个");
  return parts.join("，") || "—";
}

export const PACK_JSON_DEFAULTS: Record<string, string> = {
  price_json: JSON.stringify({}, null, 2),
  credits_json: JSON.stringify({ mode: "fixed", credits: 10000 }, null, 2),
  validity_json: JSON.stringify({ never_expires: true }, null, 2),
  limits_json: JSON.stringify({}, null, 2),
  eligibility_json: JSON.stringify({}, null, 2),
  application_json: JSON.stringify({}, null, 2),
  refund_json: JSON.stringify({ refundable: false }, null, 2),
};

export function prettyPackJson(value: Record<string, unknown> | null | undefined): string {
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

export function fetchCreditPacks(): Promise<PacksPayload> {
  return call<PacksPayload>("/api/pricing/credit-packs");
}

export function fetchCreditPack(id: string, version?: number): Promise<PackPayload> {
  const query = version === undefined ? "" : `?version=${version}`;
  return call<PackPayload>(`/api/pricing/credit-packs/${encodeURIComponent(id)}${query}`);
}

export function fetchCreditPackVersions(id: string): Promise<PackVersionsPayload> {
  return call<PackVersionsPayload>(`/api/pricing/credit-packs/${encodeURIComponent(id)}/versions`);
}

export function fetchCreditLedger(): Promise<LedgerPayload> {
  return call<LedgerPayload>("/api/pricing/ledger?limit=200");
}
