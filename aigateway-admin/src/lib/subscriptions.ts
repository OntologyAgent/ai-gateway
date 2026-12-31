/** 订阅管理与订阅成本分摊（M5.15–M5.18）前端类型与接口封装。 */

import type { PlanRow } from "./billingPlans.ts";
import { confirmHeaders } from "./confirm.ts";
import { formatMicrosAmount } from "./money.ts";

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

export type CostPeriod = {
  period: string;
  day_offset_minutes: number;
  status: string;
  locked_at?: string | null;
  locked_by?: string | null;
  explicit_bills: number;
  summary?: AllocationSummary;
  period_start?: string | null;
  period_end?: string | null;
  timezone_offset_minutes?: number;
  timezone_label?: string;
};

export type CostAllocationPayload = {
  sampled_at: string;
  period: string;
  status: string;
  summary: AllocationSummary;
  lines: AllocationLine[];
};

const BASE = (import.meta as { env?: Record<string, string> }).env?.VITE_ADMIN_API_BASE ?? "";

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

export type SubscriptionLifecycleAction = {
  holding_id: string;
  action: string;
  reason?: string;
  from?: string;
  to?: string;
  term_months?: number;
  change_id?: string | null;
  detail?: string | null;
};

export type SubscriptionLifecycleReport = {
  ok: boolean;
  status: string;
  sampled_at?: string;
  checked?: number;
  renewed?: number;
  invalidated?: number;
  skipped?: number;
  failed?: number;
  actions?: SubscriptionLifecycleAction[];
  detail?: string | null;
};

/** 手动触发一轮订阅续费 / 失效检查（需要 price.write + config.write + reload.run 与二次验证）。 */
export function runSubscriptionLifecycle(
  reauthToken: string,
  confirmToken?: string,
): Promise<SubscriptionLifecycleReport> {
  return call("/api/subscriptions/lifecycle/run", {
    method: "POST",
    headers: { "X-Reauth-Token": reauthToken, ...confirmHeaders(confirmToken) },
    body: JSON.stringify({}),
  });
}

export function fetchCostPeriods(): Promise<{ sampled_at: string; current_period?: string; timezone?: Record<string, unknown>; periods: CostPeriod[] }> {
  return call("/api/costs/periods");
}

export function fetchCostBills(period: string): Promise<{ sampled_at: string; period: string; status: string; bills: SubscriptionBill[] }> {
  return call("/api/costs/subscription-bills?period=" + encodeURIComponent(period));
}

export function fetchCostAllocation(period: string, groupBy: string): Promise<CostAllocationPayload> {
  return call("/api/costs/allocation?period=" + encodeURIComponent(period) + "&group_by=" + encodeURIComponent(groupBy));
}

export function runCostAllocation(
  period: string,
  confirmToken?: string,
): Promise<{ sampled_at: string; period: string; status: string; run_id: number; summary: AllocationSummary; lines: Record<string, unknown>[] }> {
  return call("/api/costs/allocation/run", {
    method: "POST",
    body: JSON.stringify({ period }),
    headers: confirmHeaders(confirmToken),
  });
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
  invalid: "已失效",
};

export const PERIOD_STATUS_TEXT: Record<string, string> = {
  open: "进行中",
  draft: "草稿",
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

function isoSeconds(ms: number): string {
  return new Date(ms).toISOString().replace(/\.\d{3}Z$/, "Z");
}

function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return "[" + value.map(canonicalJson).join(",") + "]";
  if (value && typeof value === "object") {
    const obj = value as Record<string, unknown>;
    return "{" + Object.keys(obj).sort().map((key) => JSON.stringify(key) + ":" + canonicalJson(obj[key])).join(",") + "}";
  }
  return JSON.stringify(value ?? null);
}

const PLAN_COMPARE_FIELDS = [
  "product_line",
  "name",
  "tier",
  "currency",
  "price_json",
  "quotas_json",
  "credit_charge_json",
  "rate_limits_json",
  "overage_json",
  "eligibility_json",
] as const;

function planNeedsRefresh(template: SubscriptionTemplate, latest: PlanRow): boolean {
  const wanted = template as unknown as Record<string, unknown>;
  const current = latest as unknown as Record<string, unknown>;
  return PLAN_COMPARE_FIELDS.some((field) => canonicalJson(wanted[field] ?? null) !== canonicalJson(current[field] ?? null));
}

/** 向导订阅区实际生效的来源：无写权限时只能选已有订阅；有权限且无已有订阅时默认新建。 */
export function effectiveSubscriptionMode(
  hasExisting: boolean,
  mode: "existing" | "new",
  canPrice: boolean,
): "existing" | "new" {
  return hasExisting && (mode === "existing" || !canPrice) ? "existing" : canPrice ? "new" : "existing";
}

/** 新建订阅时决定复用哪个套餐版本，或需要发布新版本时给出生效时间。 */
export function resolveSubscriptionPlan(
  template: SubscriptionTemplate,
  plans: PlanRow[],
  startsAt: string,
): { publish: boolean; planVersion: number; effectiveFrom: string } {
  const versions = plans.filter((plan) => plan.id === template.plan_id).sort((a, b) => b.version - a.version);
  const latest = versions[0];
  if (!latest) return { publish: true, planVersion: 1, effectiveFrom: startsAt };
  if (!planNeedsRefresh(template, latest)) {
    return { publish: false, planVersion: latest.version, effectiveFrom: startsAt };
  }
  const startMs = new Date(startsAt).getTime();
  const latestFromMs = new Date(latest.effective_from).getTime();
  const latestToMs = latest.effective_to ? new Date(latest.effective_to).getTime() : Number.NEGATIVE_INFINITY;
  const effectiveMs = Math.max(startMs, latestFromMs + 1000, Number.isFinite(latestToMs) ? latestToMs : Number.NEGATIVE_INFINITY);
  return { publish: true, planVersion: latest.version + 1, effectiveFrom: isoSeconds(effectiveMs) };
}

/** 由订阅方案模板生成「新建订阅」价格类变更操作（billing_plan.publish + holding.upsert）。 */
export function buildSubscriptionOps(
  template: SubscriptionTemplate,
  options: {
    subscriptionId: string;
    accountRef?: string;
    date: string;
    term?: string;
    planVersion?: number | null;
    plans?: PlanRow[];
    providerId?: string;
    note?: string;
    autoRenew?: boolean;
  },
): Record<string, unknown>[] {
  const termOption = templateTermOption(template, options.term ?? "month");
  const startsAt = localDateToUtcIso(options.date);
  const endsAt = localDateToUtcIso(addMonthsToDate(options.date, TERM_MONTHS[termOption.term] ?? 1));
  let publish: boolean;
  let planVersion: number;
  let effectiveFrom = startsAt;
  if (options.planVersion === undefined && options.plans !== undefined) {
    const resolved = resolveSubscriptionPlan(template, options.plans, startsAt);
    publish = resolved.publish;
    planVersion = resolved.planVersion;
    effectiveFrom = resolved.effectiveFrom;
  } else {
    publish = options.planVersion === null || options.planVersion === undefined;
    planVersion = options.planVersion ?? 1;
  }
  const providerId = options.providerId?.trim() || template.preset_id;
  const ops: Record<string, unknown>[] = [];
  if (publish) {
    ops.push({
      op: "billing_plan.publish",
      id: template.plan_id,
      provider_id: providerId,
      product_line: template.product_line,
      name: template.name,
      tier: template.tier,
      currency: template.currency,
      effective_from: effectiveFrom,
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
    provider_id: providerId,
    plan_id: template.plan_id,
    plan_version: planVersion,
    provider_account_ref: options.accountRef?.trim() ?? "",
    starts_at: startsAt,
    ends_at: endsAt,
    paid_amount_micros: termOption.price_micros,
    auto_renew: options.autoRenew !== false,
    status: "active",
    note: options.note?.trim() || (termOption.label + (termOption.discount_label ? "（" + termOption.discount_label + "）" : "")),
  });
  return ops;
}

/** 按订阅模板、周期与起始日生成不冲突的订阅编号（最多 64 字符）。 */
export function nextSubscriptionId(
  template: Pick<SubscriptionTemplate, "plan_id">,
  term: string,
  date: string,
  takenIds: Iterable<string>,
): string {
  const baseId = ("sub-" + template.plan_id + "-" + term + "-" + date.replace(/-/g, "")).slice(0, 64);
  const taken = new Set(takenIds);
  let subscriptionId = baseId;
  let suffix = 2;
  while (taken.has(subscriptionId)) {
    const tag = "-" + suffix++;
    subscriptionId = baseId.slice(0, 64 - tag.length) + tag;
  }
  return subscriptionId;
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

