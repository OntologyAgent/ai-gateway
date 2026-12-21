/** 订阅管理与订阅成本分摊（M5.15–M5.18）前端类型与接口封装。 */

import { formatMicrosAmount } from "@/lib/money";

export type TemplateTerm = {
  term: "month" | "quarter" | "year";
  label: string;
  discount_label?: string;
  price_micros: number;
  original_price_micros?: number;
};

export type SubscriptionTemplate = {
  template_id: string;
  preset_id: string;
  provider_name: string;
  product_line: string;
  plan_id: string;
  tier: string;
  name: string;
  models: string[];
  currency: string;
  terms: TemplateTerm[];
  price_json: Record<string, unknown>;
  quotas_json: Record<string, unknown>;
  credit_charge_json: Record<string, unknown>;
  rate_limits_json: Record<string, unknown>;
  overage_json: Record<string, unknown>;
  eligibility_json: Record<string, unknown>;
  note?: string | null;
  unmodeled_terms: string[];
  source: { label: string; url: string; captured_at: string };
};

export type SubscriptionBinding = {
  scope_kind: string;
  scope_value: string;
  created_at?: string;
};

export type SubscriptionRow = {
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
  plan_name?: string | null;
  plan_tier?: string | null;
  product_line?: string | null;
  plan_currency?: string | null;
  price_json: Record<string, unknown>;
  quotas_json: Record<string, unknown>;
  credit_charge_json: Record<string, unknown>;
  allowed_models: string[];
  provider_name?: string | null;
  provider_type?: string | null;
  preset_id?: string | null;
  bindings: SubscriptionBinding[];
  effective_state: string;
};

export type SubscriptionBill = {
  id: string;
  period: string;
  holding_id: string;
  provider_id: string;
  provider_account_ref?: string;
  currency: string;
  amount_micros: number;
  source: string;
  invoice_ref?: string;
  note?: string | null;
  confirmed: boolean;
  plan_id?: string | null;
  plan_version?: number | null;
  starts_at?: string | null;
  ends_at?: string | null;
  paid_amount_micros?: number | null;
};

export type AllocationLine = {
  org?: string;
  project?: string;
  model?: string;
  key?: string;
  org_id?: string;
  project_id?: string;
  model_name?: string;
  virtual_key_id?: string;
  currency: string;
  amount_micros: number;
  tokens_in: number;
  tokens_out: number;
  tokens_total: number;
  weight_value: number;
  event_count: number;
  unallocated: number;
  unallocated_reason?: string | null;
  reference_unit_price_micros: number | null;
};

export type CurrencyTotal = {
  currency: string;
  bill_micros: number;
  allocated_micros: number;
  unallocated_micros: number;
  tokens_total: number;
  event_count: number;
  reference_unit_price_micros: number | null;
};

export type UnratedSummary = { reason: string; event_count: number; tokens_in: number; tokens_out: number };

export type AllocationSummary = {
  rule_version?: string;
  currency_totals?: CurrencyTotal[];
  unrated?: UnratedSummary[];
};

export type CostAdjustment = {
  id: string;
  period: string;
  target: Record<string, unknown>;
  amount_micros: number;
  currency: string;
  reason: string;
  created_at: string;
  created_by?: string | null;
};

export type CostRecomputeCurrencyTotal = {
  amount_micros: number;
  calls: number;
  tokens_in: number;
  tokens_out: number;
  cached_tokens?: number;
};

export type CostRecomputeTotals = {
  event_count?: number;
  priced_events?: number;
  unpriced_events?: number;
  calls?: number;
  tokens_in?: number;
  tokens_out?: number;
  cached_tokens?: number;
  unpriced_calls?: number;
  unpriced_tokens?: number;
  unpriced_ratio?: number | null;
  by_reason?: Record<string, number>;
  by_currency?: Record<string, CostRecomputeCurrencyTotal>;
};

export type CostRecomputeDiff = {
  baseline?: string;
  by_currency?: Record<string, { amount_delta_micros?: number; calls_delta?: number; tokens_delta?: number }>;
  amount_delta_micros_by_currency?: Record<string, number>;
  added_lines?: number;
  removed_lines?: number;
  changed_lines?: number;
  diff_lines?: CostRecomputeDiffLine[];
};

export type CostRecomputeLine = {
  org_id: string;
  project_id: string;
  model: string;
  endpoint_id: string;
  provider_id: string;
  currency: string;
  priced: boolean;
  calls: number;
  tokens_in: number;
  tokens_out: number;
  cached_tokens: number;
  cost_micros: number;
  unpriced_calls: number;
  unpriced_tokens: number;
  reasons: string[];
};

export type CostRecomputeDiffLine = {
  key: {
    org_id?: string;
    project_id?: string;
    model?: string;
    endpoint_id?: string;
    provider_id?: string;
    currency?: string;
    priced?: boolean;
  };
  before: CostRecomputeLine | null;
  after: CostRecomputeLine | null;
  delta: {
    calls?: number;
    tokens_in?: number;
    tokens_out?: number;
    tokens?: number;
    cached_tokens?: number;
    cost_micros?: number;
    unpriced_calls?: number;
    unpriced_tokens?: number;
  };
};

export type CostRecomputeRun = {
  id: string;
  period: string;
  version: number;
  change_id?: string | null;
  actor?: string | null;
  source_ip?: string | null;
  reason?: string | null;
  note?: string | null;
  created_at?: string | null;
  day_offset_minutes: number;
  period_start?: string | null;
  period_end?: string | null;
  event_count: number;
  priced_events: number;
  unpriced_events: number;
  totals: CostRecomputeTotals;
  before_run_id?: string | null;
  before?: CostRecomputeTotals | null;
  diff: CostRecomputeDiff;
  lines?: CostRecomputeLine[];
};

export type CostRecomputeApiCost = {
  run_id: string;
  latest_version: number;
  version: number;
  created_at?: string | null;
  actor?: string | null;
  reason?: string | null;
  event_count: number;
  priced_events: number;
  unpriced_events: number;
  totals: CostRecomputeTotals;
  diff: CostRecomputeDiff;
};

export type CostRecomputeRunsPayload = {
  sampled_at: string;
  period: string;
  status: string;
  locked_at?: string | null;
  locked_by?: string | null;
  day_offset_minutes: number;
  timezone_offset_minutes: number;
  timezone_label: string;
  period_start: string;
  period_end: string;
  latest: CostRecomputeRun | null;
  runs: CostRecomputeRun[];
};

export type CostPeriod = {
  period: string;
  day_offset_minutes: number;
  status: string;
  locked_at?: string | null;
  locked_by?: string | null;
  explicit_bills: number;
  summary?: AllocationSummary;
  adjustments?: CostAdjustment[];
  period_start?: string | null;
  period_end?: string | null;
  timezone_offset_minutes?: number;
  timezone_label?: string;
  api_cost?: CostRecomputeApiCost | null;
};

export type CostAllocationPayload = {
  sampled_at: string;
  period: string;
  status: string;
  summary: AllocationSummary;
  lines: AllocationLine[];
  adjustments: CostAdjustment[];
};

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

async function call<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(BASE + url, {
    ...init,
    headers: { Accept: "application/json", ...(init?.body ? { "Content-Type": "application/json" } : {}), ...(init?.headers ?? {}) },
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string };
  if (!res.ok) throw new Error(body.detail || body.error || "HTTP " + res.status);
  return body as T;
}

export function fetchSubscriptionTemplates(presetId?: string, model?: string): Promise<{ template_version: string; templates: SubscriptionTemplate[] }> {
  const params = new URLSearchParams();
  if (presetId) params.set("preset_id", presetId);
  if (model) params.set("model", model);
  const q = params.toString();
  return call("/api/pricing/subscription-templates" + (q ? "?" + q : ""));
}

export function fetchSubscriptions(params?: { preset_id?: string; provider_id?: string; model?: string; state?: string }): Promise<{ sampled_at: string; subscriptions: SubscriptionRow[] }> {
  const search = new URLSearchParams();
  if (params?.preset_id) search.set("preset_id", params.preset_id);
  if (params?.provider_id) search.set("provider_id", params.provider_id);
  if (params?.model) search.set("model", params.model);
  if (params?.state) search.set("state", params.state);
  const q = search.toString();
  return call("/api/subscriptions" + (q ? "?" + q : ""));
}

export function fetchCostPeriods(): Promise<{ sampled_at: string; current_period?: string; timezone?: Record<string, unknown>; periods: CostPeriod[] }> {
  return call("/api/costs/periods");
}

export function fetchCostRecomputeRuns(period: string, limit?: number): Promise<CostRecomputeRunsPayload> {
  const params = new URLSearchParams({ period });
  if (limit) params.set("limit", String(limit));
  return call("/api/costs/recompute-runs?" + params.toString());
}

export function fetchCostBills(period: string): Promise<{ sampled_at: string; period: string; status: string; bills: SubscriptionBill[] }> {
  return call("/api/costs/subscription-bills?period=" + encodeURIComponent(period));
}

export function fetchCostAllocation(period: string, groupBy: string): Promise<CostAllocationPayload> {
  return call("/api/costs/allocation?period=" + encodeURIComponent(period) + "&group_by=" + encodeURIComponent(groupBy));
}

export function fetchCostAdjustments(period: string): Promise<{ sampled_at: string; period: string; adjustments: CostAdjustment[] }> {
  return call("/api/costs/adjustments?period=" + encodeURIComponent(period));
}

export function runCostAllocation(period: string): Promise<{ sampled_at: string; period: string; status: string; run_id: number; summary: AllocationSummary; lines: Record<string, unknown>[] }> {
  return call("/api/costs/allocation/run", { method: "POST", body: JSON.stringify({ period }) });
}

/** 金额输入（元/美元）转整数 micros；非法返回 null。 */
export function parseMoneyToMicros(text: string): number | null {
  const trimmed = text.trim();
  if (!/^\d+(\.\d{1,6})?$/.test(trimmed)) return null;
  const parts = trimmed.split(".");
  const whole = Number(parts[0]);
  const frac = (parts[1] ?? "").padEnd(6, "0").slice(0, 6);
  const value = whole * 1_000_000 + Number(frac || "0");
  return Number.isSafeInteger(value) ? value : null;
}

export function formatMicros(micros: number | null | undefined, currency: string): string {
  if (micros === null || micros === undefined) return "—";
  return formatMicrosAmount(micros, currency);
}

export function formatReferencePrice(micros: number | null | undefined, currency: string): string {
  if (micros === null || micros === undefined) return "—";
  return formatMicrosAmount(micros, currency, 4) + "/百万 tokens（参考）";
}

export const HOLDING_STATE_TEXT: Record<string, string> = {
  active: "生效中",
  scheduled: "未开始",
  expired: "已过期",
  cancelled: "已取消",
};

export const PERIOD_STATUS_TEXT: Record<string, string> = {
  open: "进行中",
  draft: "草稿",
  locked: "已锁定",
};

export const SCOPE_KIND_TEXT: Record<string, string> = {
  provider_id: "接入方",
  endpoint_id: "接入点",
  virtual_key: "虚拟密钥",
  org: "组织",
  subject: "主体",
};

export const UNRATED_REASON_TEXT: Record<string, string> = {
  no_subscription_binding: "未绑定订阅",
  ambiguous_subscription: "多个订阅归属不唯一",
  no_active_subscription: "订阅不在有效期",
  missing_plan_version: "缺少套餐版本",
  model_not_covered: "模型不在套餐白名单",
  missing_tokens: "缺少令牌数",
  billing_conflict: "按量与订阅冲突",
};

/** 由订阅方案模板生成「新建订阅」价格类变更操作（billing_plan.publish + holding.upsert）。 */
const TERM_MONTHS: Record<string, number> = { month: 1, quarter: 3, year: 12 };

export const TERM_UNIT_LABEL: Record<string, string> = { month: "月", quarter: "季", year: "年" };

function localDateToUtcIso(date: string): string {
  return new Date(date + "T00:00:00").toISOString().replace(/\.\d{3}Z$/, "Z");
}

function addMonthsToDate(date: string, months: number): string {
  const [year, month, day] = date.split("-").map(Number);
  const target = new Date(year, month - 1 + months, day);
  return target.getFullYear() + "-" + String(target.getMonth() + 1).padStart(2, "0") + "-" + String(target.getDate()).padStart(2, "0");
}

export function templateTermOption(template: SubscriptionTemplate, term: string): TemplateTerm {
  return (
    template.terms.find((item) => item.term === term) ??
    template.terms.find((item) => item.term === "month") ??
    template.terms[0]
  );
}

/** 由订阅方案模板生成「新建订阅」价格类变更操作（billing_plan.publish + holding.upsert）。 */
export function buildSubscriptionOps(
  template: SubscriptionTemplate,
  options: { subscriptionId: string; accountRef?: string; date: string; term?: string; planVersion?: number | null; note?: string },
): Record<string, unknown>[] {
  const termOption = templateTermOption(template, options.term ?? "month");
  const startsAt = localDateToUtcIso(options.date);
  const endsAt = localDateToUtcIso(addMonthsToDate(options.date, TERM_MONTHS[termOption.term] ?? 1));
  const ops: Record<string, unknown>[] = [];
  if (options.planVersion === null || options.planVersion === undefined) {
    ops.push({
      op: "billing_plan.publish",
      id: template.plan_id,
      provider_id: template.preset_id,
      product_line: template.product_line,
      name: template.name,
      tier: template.tier,
      currency: template.currency,
      effective_from: startsAt,
      price_json: template.price_json,
      quotas_json: template.quotas_json,
      credit_charge_json: template.credit_charge_json,
      rate_limits_json: template.rate_limits_json,
      overage_json: template.overage_json,
      eligibility_json: template.eligibility_json,
      note: template.note ?? "",
    });
  }
  ops.push({
    op: "billing_plan_holding.upsert",
    id: options.subscriptionId,
    provider_id: template.preset_id,
    plan_id: template.plan_id,
    plan_version: options.planVersion ?? 1,
    provider_account_ref: options.accountRef?.trim() ?? "",
    starts_at: startsAt,
    ends_at: endsAt,
    paid_amount_micros: termOption.price_micros,
    auto_renew: true,
    status: "active",
    note: options.note?.trim() || (termOption.label + (termOption.discount_label ? "（" + termOption.discount_label + "）" : "")),
  });
  return ops;
}

export function buildBindingOp(holdingId: string, scopeKind: string, scopeValue: string): Record<string, unknown> {
  return { op: "subscription_binding.upsert", holding_id: holdingId, scope_kind: scopeKind, scope_value: scopeValue };
}

export function buildUnbindOp(holdingId: string, scopeKind: string, scopeValue: string): Record<string, unknown> {
  return { op: "subscription_binding.remove", holding_id: holdingId, scope_kind: scopeKind, scope_value: scopeValue };
}

export function buildBillOp(period: string, holdingId: string, amountMicros: number, invoiceRef: string, note: string): Record<string, unknown> {
  return {
    op: "subscription_cost.record",
    period,
    holding_id: holdingId,
    amount_micros: amountMicros,
    source: "manual",
    invoice_ref: invoiceRef.trim(),
    note: note.trim(),
  };
}

export function buildLockOp(period: string): Record<string, unknown> {
  return { op: "cost_period.lock", period };
}

export function buildRecomputeOp(period: string, note?: string): Record<string, unknown> {
  const op: Record<string, unknown> = { op: "cost_recompute.run", period };
  const trimmed = note?.trim();
  if (trimmed) op.note = trimmed;
  return op;
}

export function buildAdjustmentOp(period: string, target: Record<string, unknown>, amountMicros: number, currency: string, reason: string): Record<string, unknown> {
  return { op: "cost_adjustment.create", period, target_json: target, amount_micros: amountMicros, currency, reason: reason.trim() };
}

export type SubscriptionAccessModel = {
  client: string;
  upstream: string;
  context_window?: number | null;
  max_output_tokens?: number | null;
  input_modalities?: string[] | null;
  effort_levels?: string[] | null;
  effort_default?: string | null;
};

export type SubscriptionAccess = {
  preset_id: string;
  provider_name: string;
  protocols: string[];
  base_urls: Record<string, string>;
  icon_key?: string | null;
  brand_color?: string | null;
  website?: string | null;
  api_key_url?: string | null;
  default_models: SubscriptionAccessModel[];
};

export type SubscriptionKeyCheck = {
  ok: true;
  template_id: string;
  preset_id: string;
  provider_name: string;
  model_count: number;
  matched_models: string[];
  available_models: string[];
  access: SubscriptionAccess;
};

const KEY_CHECK_ERRORS: Record<string, string> = {
  subscription_template_not_found: "找不到订阅模板",
  access_preset_missing: "这个订阅模板还没有接入配置",
  template_id_required: "缺少订阅模板编号",
  api_key_required: "API-Key 必填",
  invalid_api_key: "API-Key 格式不对",
  models_url_missing: "接入配置缺少模型列表地址",
  models_unreachable: "上游模型列表接口连不上",
  models_invalid_json: "上游模型列表接口返回的不是 JSON",
  models_http_error: "上游模型列表接口返回错误",
  key_rejected: "API-Key 被上游拒绝",
};

/** 验证订阅对应的 API-Key 是否可用：只发一次验证请求，不落库；失败抛错，detail 已含可读原因。 */
export async function verifySubscriptionKey(templateId: string, apiKey: string): Promise<SubscriptionKeyCheck> {
  let res: Response;
  try {
    res = await fetch(BASE + "/api/subscriptions/verify-key", {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ template_id: templateId, api_key: apiKey }),
    });
  } catch {
    throw new Error("管理面不可达");
  }
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效，请重新登录");
  }
  const body = (await res.json().catch(() => ({}))) as Partial<SubscriptionKeyCheck> & { error?: string; detail?: string };
  if (!res.ok) {
    throw new Error(body.detail || KEY_CHECK_ERRORS[body.error ?? ""] || body.error || "HTTP " + res.status);
  }
  return body as SubscriptionKeyCheck;
}

function slugAccess(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
}

function deriveAccessCredentialRef(providerId: string): string {
  const base = providerId.toUpperCase().replace(/[^A-Z0-9]+/g, "_");
  return (/^[A-Z]/.test(base) ? base : "KEY_" + base) + "_API_KEY";
}

const ACCESS_SHORT_PROTOCOL: Record<string, string> = {
  anthropic_messages: "anthropic",
  openai_chat: "chat",
  openai_responses: "responses",
};

/** 按已有接入方编号给新接入方挑一个不冲突的编号（小写字母、数字、- _，最长 64）。 */
export function nextProviderId(base: string, takenProviderIds: Iterable<string>): string {
  const used = new Set(takenProviderIds);
  const clean = (base || "subscription").toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "") || "subscription";
  let candidate = clean.slice(0, 64);
  let suffix = 2;
  while (used.has(candidate)) {
    candidate = (clean.slice(0, 56) + "-" + suffix++).slice(0, 64);
  }
  return candidate;
}

export type SubscriptionAccessPlan = {
  providerId: string;
  providerName: string;
  providerOp: Record<string, unknown>;
  /** 第二步文档：provider.set_secret（敏感，走二次认证）+ 该接入方全部 endpoint.upsert。 */
  credentialOps: Record<string, unknown>[];
  bindingOp: Record<string, unknown>;
  endpointCount: number;
  models: string[];
};

/** 由订阅模板与验证通过的接入配置生成「接入方 → 密钥与线路 → 绑定订阅」三份变更文档的内容。 */
export function buildSubscriptionAccessOps(
  template: SubscriptionTemplate,
  access: SubscriptionAccess,
  options: {
    apiKey: string;
    providerId: string;
    providerName: string;
    subscriptionId: string;
    models: string[];
    takenEndpointIds: Iterable<string>;
  },
): SubscriptionAccessPlan {
  const apiKey = options.apiKey.trim();
  if (!apiKey) throw new Error("API-Key 不能空");
  const models = options.models.filter(Boolean);
  if (models.length === 0) throw new Error("至少要有 1 个可用模型才能创建接入");
  const protocols = access.protocols ?? [];
  if (protocols.length === 0) throw new Error("接入配置没有可用协议面");
  const taken = new Set(options.takenEndpointIds);
  const credentialOps: Record<string, unknown>[] = [{ op: "provider.set_secret", id: options.providerId, secret: apiKey }];
  let endpointCount = 0;
  for (const model of models) {
    const meta = (access.default_models ?? []).find((item) => item.client === model || item.upstream === model);
    const client = meta?.client ?? model;
    const upstream = meta?.upstream ?? model;
    for (const protocol of protocols) {
      const baseUrl = (access.base_urls?.[protocol] ?? "").trim();
      if (!baseUrl) throw new Error("接入配置缺少协议地址：" + protocol);
      const baseId = (options.providerId + "-" + slugAccess(client) + "-" + (ACCESS_SHORT_PROTOCOL[protocol] ?? "line")).slice(0, 64);
      let endpointId = baseId;
      let suffix = 2;
      while (taken.has(endpointId)) endpointId = (baseId.slice(0, 60) + "-" + suffix++).slice(0, 64);
      taken.add(endpointId);
      const op: Record<string, unknown> = {
        op: "endpoint.upsert",
        id: endpointId,
        provider_id: options.providerId,
        model_name: client,
        native_format: protocol,
        upstream_model: upstream,
        base_url: baseUrl,
        model_kind: "chat",
        priority: Math.max(1, 100 - endpointCount),
        enabled: true,
      };
      if (meta?.context_window) op.context_window = meta.context_window;
      if (meta?.max_output_tokens) op.max_output_tokens = meta.max_output_tokens;
      if (meta?.input_modalities?.length) op.input_modalities = meta.input_modalities;
      if (meta?.effort_levels?.length) op.effort_levels = meta.effort_levels;
      if (meta?.effort_default) op.effort_default = meta.effort_default;
      credentialOps.push(op);
      endpointCount += 1;
    }
  }
  const providerOp: Record<string, unknown> = {
    op: "provider.upsert",
    id: options.providerId,
    name: options.providerName,
    credential_ref: deriveAccessCredentialRef(options.providerId),
    enabled: true,
    type: access.preset_id || template.preset_id,
  };
  if (access.brand_color) providerOp.logo_color = access.brand_color;
  if (access.website) providerOp.website = access.website;
  if (access.api_key_url) providerOp.api_key_url = access.api_key_url;
  return {
    providerId: options.providerId,
    providerName: options.providerName,
    providerOp,
    credentialOps,
    bindingOp: buildBindingOp(options.subscriptionId, "provider_id", options.providerId),
    endpointCount,
    models,
  };
}

