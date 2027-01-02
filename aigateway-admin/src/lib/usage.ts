export type EndpointUsage = { endpoint_id: string; total: number; failed: number };

export type UsageSummary = {
  window_hours: number;
  window_days: number;
  from_day: string;
  to_day: string;
  sampled_at: string;
  last_event_at: string | null;
  total: number;
  failed: number;
  rejected: number;
  /** 可用率 = 非 5xx / 总调用；无调用时为 null。 */
  availability_rate: number | null;
  /** 错误率 = (5xx + 被拒 401/429) / 总调用；无调用时为 null。 */
  error_rate: number | null;
  tokens_in: number;
  tokens_out: number;
  cached_tokens: number;
  not_captured: number;
  by_status: Record<string, number>;
  by_endpoint: EndpointUsage[];
  timezone_offset_minutes: number;
  timezone_label: string;
};

export type UsageDimension = "day" | "org" | "project" | "application" | "key" | "user" | "team" | "agent" | "model" | "provider";

export type UsageAggregateRow = {
  label: string;
  group: Record<string, string | null>;
  calls: number;
  failed: number;
  rejected: number;
  tokens_in: number;
  tokens_out: number;
  cached_tokens: number;
  not_captured: number;
  last_event_at: string | null;
};

export type UsageTotals = {
  calls: number;
  failed: number;
  rejected: number;
  tokens_in: number;
  tokens_out: number;
  cached_tokens: number;
  not_captured: number;
};

export type UsageAggregate = {
  sampled_at: string;
  from_day: string;
  to_day: string;
  window_days: number;
  group_by: UsageDimension[];
  filters: Record<string, string | number>;
  rows: UsageAggregateRow[];
  totals: UsageTotals;
  total_groups: number;
  limit: number;
  truncated: boolean;
  timezone_offset_minutes: number;
  timezone_label: string;
};

/** 一次调用的记账凭据：归属 + 计量。没有请求内容，接口也只给这组字段。 */
export type UsageEvent = {
  request_id: string;
  ts: string;
  org_id: string | null;
  org_kind: string | null;
  subject_kind: string | null;
  subject_id: string | null;
  virtual_key_id: string | null;
  project_id: string | null;
  application_id: string | null;
  tool_id: string | null;
  model: string | null;
  endpoint_id: string | null;
  status_code: number | null;
  tokens_in: number | null;
  tokens_out: number | null;
  cached_tokens: number | null;
  usage_state: string | null;
  latency_ms: number | null;
  ttft_ms: number | null;
  /** #352：MCP 桥接实际执行的工具调用次数（非桥接与老库为 null）。 */
  mcp_tool_calls: number | null;
  /** #352：MCP 桥接实际上游轮数（含最终回答轮；非桥接与老库为 null）。 */
  mcp_rounds: number | null;
  upstream_attempts: number | null;
  circuit_probe: "recovered" | "unrecovered" | "reopened" | null;
  /** #98：项目 / 应用 / 工具归属来源：key = 密钥默认，request = 请求声明，null = 无来源（老库缺列）。 */
  project_source: "key" | "request" | null;
  application_source: "key" | "request" | null;
  tool_source: "key" | "request" | null;
  /** #280：密钥归属类别：personal / team_member / team / service_account / agent；老库与历史行为 null。 */
  key_type: "personal" | "team_member" | "team" | "service_account" | "agent" | null;
  /** #280：密钥默认归属项目；请求声明覆盖有效项目时仍保留；无绑定与老库为 null。 */
  key_project_id: string | null;
};

/** #352：按请求的 MCP 工具调用明细（不含地址、令牌、参数与结果正文）。 */
export type McpToolCallDetail = {
  call_index: number;
  round: number;
  server_name: string;
  tool_name: string;
  outcome: string;
  duration_ms: number;
};

export type UsageEventByRequest = {
  sampled_at: string;
  event: UsageEvent | null;
  rejected: Record<string, unknown> | null;
  estimated_cost: unknown;
  mcp_calls: McpToolCallDetail[];
};

export type UsageEventFilter = {
  hours: number;
  org?: string;
  project?: string;
  key?: string;
  model?: string;
  status?: string;
  requestId?: string;
  from?: string;
  to?: string;
  limit: number;
  offset: number;
};

export type UsageEventPage = {
  total: number;
  failed: number;
  rejected: number;
  tokens_in: number;
  tokens_out: number;
  limit: number;
  offset: number;
  rows: UsageEvent[];
};

export type UsageFacets = {
  orgs: { id: string; total: number }[];
  models: { id: string; total: number }[];
  keys: { id: string; total: number }[];
  statuses: { code: number; total: number }[];
  timezone_offset_minutes: number;
  timezone_label: string;
};

export type UsageTimezoneInfo = {
  key: string;
  value: string | null;
  offset_minutes: number;
  label: string;
  config_valid: boolean;
  stored_offset_minutes: number | null;
  stored_label: string;
  usage_db_configured: boolean;
  rebuild_required: boolean;
  rebuilding: boolean;
};

export type UsageRebuildOutcome = {
  required: boolean;
  attempted: boolean;
  ok: boolean;
  detail: string | null;
  offset_minutes: number | null;
  timezone_label: string | null;
  events: number | null;
};

export type UsageRebuildResponse = {
  ok: boolean;
  reload: { called: boolean; ok: boolean | null; detail: string | null; endpoint_count?: number };
  rebuild: UsageRebuildOutcome;
  error?: string;
  detail?: string;
};

export type UsageQueueHealth = {
  capacity: number;
  queued: number;
  dropped: number;
  dropped_closed: number;
  missing_model: number;
  attribution_discards: number;
};

export type UsageWriteHealth = {
  count: number;
  failed: number;
  last_ms: number;
  max_ms: number;
};

export type UsageGatewayHealth =
  | { ok: true; sink: string | null; queue: UsageQueueHealth; write: UsageWriteHealth | null }
  | { ok: false; kind: string; detail: string };

export type UsageDbHealth = {
  configured: boolean;
  size_bytes: number | null;
  last_rebuilt_at: string | null;
  stored_offset_minutes: number | null;
  stored_label: string;
};

export type UsageHealthInfo = {
  sampled_at: string;
  gateway: UsageGatewayHealth;
  usage_db: UsageDbHealth;
};

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

async function get(path: string): Promise<unknown> {
  const res = await fetch(BASE + path, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string };
    throw new Error(body.error ?? "HTTP " + res.status);
  }
  return res.json();
}

export async function fetchUsageSummary(windowDays = 1): Promise<UsageSummary> {
  return (await get("/api/usage/summary?window_days=" + windowDays)) as UsageSummary;
}

/** 概览近 24 小时滚动窗口汇总（/api/usage/summary/window，按 UTC 计算，不受统计时区零点影响）。 */
export type OverviewWindowSummary = {
  sampled_at: string;
  hours: number;
  total: number;
  failed: number;
  rejected: number;
  by_status: Record<string, number>;
};

export type UsageWindowRates = {
  availabilityRate: number | null;
  errorRate: number | null;
};

function round4(value: number): number {
  return Math.round(value * 10000) / 10000;
}

export async function fetchOverviewWindowSummary(hours = 24): Promise<OverviewWindowSummary> {
  return (await get("/api/usage/summary/window?hours=" + hours)) as OverviewWindowSummary;
}

/** 可用率 = 非 5xx / 总请求；错误率 = (5xx + 被拒 401/429) / 总请求；无请求时为 null。 */
export function usageWindowRates(usage: Pick<OverviewWindowSummary, "total" | "failed" | "rejected">): UsageWindowRates {
  if (usage.total === 0) return { availabilityRate: null, errorRate: null };
  return {
    availabilityRate: round4((usage.total - usage.failed) / usage.total),
    errorRate: round4((usage.failed + usage.rejected) / usage.total),
  };
}

export type UsageAggregateFilter = {
  org?: string;
  project?: string;
  application?: string;
  key?: string;
  user?: string;
  team?: string;
  agent?: string;
  model?: string;
  provider?: string;
};

export async function fetchUsageAggregate(params: {
  windowDays?: number;
  fromDay?: string;
  toDay?: string;
  groupBy: UsageDimension;
  limit?: number;
  filters?: UsageAggregateFilter;
}): Promise<UsageAggregate> {
  const query = new URLSearchParams({
    group_by: params.groupBy,
    limit: String(params.limit ?? 50),
  });
  if (params.fromDay && params.toDay) {
    query.set("from_day", params.fromDay);
    query.set("to_day", params.toDay);
  } else {
    query.set("window_days", String(params.windowDays ?? 1));
  }
  for (const [name, value] of Object.entries(params.filters ?? {})) {
    if (value) query.set(name, value);
  }
  return (await get("/api/usage/aggregate?" + query.toString())) as UsageAggregate;
}

export type UsageSpendRow = {
  id: string;
  calls: number;
  tokens: number;
  spent_micros: number;
  unpriced_tokens: number;
};

export type UsageSpend = {
  sampled_at: string;
  from_day: string;
  to_day: string;
  window_days: number;
  group_by: string;
  rows: UsageSpendRow[];
  totals: { calls: number; tokens: number; spent_micros: number; unpriced_tokens: number };
  total_groups: number;
  limit: number;
  truncated: boolean;
  timezone_offset_minutes: number;
  timezone_label: string;
};

export async function fetchUsageSpend(params: {
  windowDays?: number;
  fromDay?: string;
  toDay?: string;
  groupBy: string;
  limit?: number;
  filters?: UsageAggregateFilter;
}): Promise<UsageSpend> {
  const query = new URLSearchParams({
    group_by: params.groupBy,
    limit: String(params.limit ?? 10),
  });
  if (params.fromDay && params.toDay) {
    query.set("from_day", params.fromDay);
    query.set("to_day", params.toDay);
  } else {
    query.set("window_days", String(params.windowDays ?? 1));
  }
  for (const [name, value] of Object.entries(params.filters ?? {})) {
    if (value) query.set(name, value);
  }
  return (await get("/api/usage/spend?" + query.toString())) as UsageSpend;
}

export type UsageUnpricedReason = "missing_price" | "missing_tokens" | "missing_endpoint";

export type UsageUnpricedRow = {
  id: string;
  calls: number;
  tokens: number;
  unpriced_calls: number;
  unpriced_tokens: number;
  unpriced_ratio: number | null;
  reasons: UsageUnpricedReason[];
  by_reason: Record<UsageUnpricedReason, number>;
};

export type UsageUnpriced = {
  sampled_at: string;
  from_day: string;
  to_day: string;
  window_days: number;
  group_by: string;
  reason: string | null;
  rows: UsageUnpricedRow[];
  totals: {
    calls: number;
    tokens: number;
    unpriced_calls: number;
    unpriced_tokens: number;
    unpriced_ratio: number | null;
    by_reason: Record<UsageUnpricedReason, number>;
  };
  total_groups: number;
  limit: number;
  truncated: boolean;
  timezone_offset_minutes: number;
  timezone_label: string;
};

export async function fetchUsageUnpriced(params: {
  windowDays?: number;
  fromDay?: string;
  toDay?: string;
  groupBy?: string;
  reason?: string;
  limit?: number;
}): Promise<UsageUnpriced> {
  const query = new URLSearchParams({
    group_by: params.groupBy ?? "model",
    limit: String(params.limit ?? 20),
  });
  if (params.fromDay && params.toDay) {
    query.set("from_day", params.fromDay);
    query.set("to_day", params.toDay);
  } else {
    query.set("window_days", String(params.windowDays ?? 1));
  }
  if (params.reason) query.set("reason", params.reason);
  return (await get("/api/usage/unpriced?" + query.toString())) as UsageUnpriced;
}

export async function fetchUsageTimezone(): Promise<UsageTimezoneInfo> {
  return (await get("/api/system/usage-timezone")) as UsageTimezoneInfo;
}

/** 重试重建用量日汇总：先幂等重载网关，再按当前统计时区全量重建（页面与对话共用）。 */
export async function rebuildUsageDaily(): Promise<UsageRebuildResponse> {
  const res = await fetch(BASE + "/api/system/usage-rebuild", {
    method: "POST",
    headers: { Accept: "application/json" },
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await res.json().catch(() => null)) as
    | (UsageRebuildResponse & { error?: string; detail?: string; message?: string })
    | null;
  if (!res.ok) {
    throw new Error(body?.detail || body?.message || body?.error || "HTTP " + res.status);
  }
  if (!body) {
    throw new Error("重建接口返回了空内容");
  }
  return body;
}

export async function fetchUsageHealth(): Promise<UsageHealthInfo> {
  return (await get("/api/system/usage-health")) as UsageHealthInfo;
}

export async function fetchUsageFacets(): Promise<UsageFacets> {
  return (await get("/api/usage/facets")) as UsageFacets;
}

export type UsageWindowSummary = {
  sampled_at: string;
  hours: number;
  total: number;
  failed: number;
  rejected: number;
  by_status: Record<string, number>;
};

export async function fetchUsageWindowSummary(params: { hours?: number } = {}): Promise<UsageWindowSummary> {
  const query = new URLSearchParams({ hours: String(params.hours ?? 24) });
  return (await get("/api/usage/events/summary?" + query.toString())) as UsageWindowSummary;
}

export async function fetchUsageEvents(filter: UsageEventFilter): Promise<UsageEventPage> {
  const params = new URLSearchParams({
    hours: String(filter.hours),
    limit: String(filter.limit),
    offset: String(filter.offset),
  });
  if (filter.org) params.set("org", filter.org);
  if (filter.project) params.set("project", filter.project);
  if (filter.key) params.set("key", filter.key);
  if (filter.model) params.set("model", filter.model);
  if (filter.status) params.set("status", filter.status);
  if (filter.requestId) params.set("request_id", filter.requestId);
  if (filter.from) params.set("from", filter.from);
  if (filter.to) params.set("to", filter.to);
  return (await get("/api/usage/events?" + params.toString())) as UsageEventPage;
}
