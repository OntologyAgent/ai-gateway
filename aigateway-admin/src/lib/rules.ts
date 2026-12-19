/** 计价规则集（V1.2 WP1）：只读管理库 price_rules；写入走变更文档的 price_rule.publish。 */

export type RuleRow = {
  id: string;
  version: number;
  provider_id: string;
  provider_name?: string | null;
  model: string;
  native_format: string;
  currency: string;
  effective_from: string;
  effective_to?: string | null;
  base_price_id?: string | null;
  pricing_model_type: string;
  rule_json: Record<string, unknown>;
  note?: string | null;
  created_at?: string;
  change_id?: string | null;
  state: string;
};

export type PriceRulesPayload = { sampled_at: string; rules: RuleRow[] };
export type PriceRulePayload = { sampled_at: string; rule: RuleRow };
export type PriceRuleVersionsPayload = { sampled_at: string; id: string; versions: RuleRow[] };

export const RULE_MODEL_TYPE_OPTIONS: { value: string; label: string }[] = [
  { value: "rule_set", label: "组合规则集（rule_set）" },
  { value: "unit", label: "unit · 数量 × 单价" },
  { value: "tiered_graduated", label: "tiered_graduated · 累进分档" },
  { value: "tiered_volume", label: "tiered_volume · 整单跳档" },
  { value: "bulk", label: "bulk · 整单跳档（别名）" },
  { value: "package", label: "package · 按包取整" },
  { value: "percentage", label: "percentage · 按基数百分比" },
  { value: "dimensional_matrix", label: "dimensional_matrix · 多维查表" },
  { value: "allowance", label: "allowance · 免费额度" },
  { value: "free", label: "free · 免费" },
  { value: "fixed_fee", label: "fixed_fee · 固定费用" },
  { value: "cel_expression", label: "cel_expression · CEL 表达式" },
];

export const RULE_MODEL_TYPE_LABEL: Record<string, string> = Object.fromEntries(
  RULE_MODEL_TYPE_OPTIONS.map((item) => [item.value, item.label])
);

export function pricingModelTypeLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return RULE_MODEL_TYPE_LABEL[value] ?? value;
}

export function defaultRuleJson(modelType: string): string {
  if (modelType === "rule_set") {
    return JSON.stringify(
      { include_base_price: true, components: [], modifiers: [], credits: [] },
      null,
      2
    );
  }
  return JSON.stringify({ meter: "input_tokens", params: {} }, null, 2);
}

export function prettyRuleJson(rule: Record<string, unknown> | null | undefined): string {
  return JSON.stringify(rule ?? {}, null, 2);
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

export function fetchPriceRules(): Promise<PriceRulesPayload> {
  return call<PriceRulesPayload>("/api/pricing/rules");
}

export function fetchPriceRule(id: string, version?: number): Promise<PriceRulePayload> {
  const query = version === undefined ? "" : `?version=${version}`;
  return call<PriceRulePayload>(`/api/pricing/rules/${encodeURIComponent(id)}${query}`);
}

export function fetchPriceRuleVersions(id: string): Promise<PriceRuleVersionsPayload> {
  return call<PriceRuleVersionsPayload>(`/api/pricing/rules/${encodeURIComponent(id)}/versions`);
}
