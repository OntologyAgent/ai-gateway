/** 上游动态跟踪（V1.2 WP5A）：/api/tracking/* 数据层。 */
import type { Endpoint } from "@/lib/endpoints";
import { confirmHeaders } from "@/lib/confirm";

export type TrackingSource = {
  provider_id: string;
  source_id: string;
  kind: string;
  url: string;
  label: string;
  extract_hint: string;
  enabled: boolean;
  origin: string;
  template_overridden: boolean;
  last_checked_at?: string | null;
  last_changed_at?: string | null;
  last_http_status?: number | null;
  last_error?: string | null;
  last_snapshot_id?: number | null;
  created_at?: string;
  updated_at?: string;
};

export type TrackingProvider = {
  provider_id: string;
  name: string;
  enabled: boolean;
  type?: string | null;
  enabled_endpoints: number;
  explicit_enabled: boolean | null;
  tracking_enabled: boolean;
  scope_status: string;
  enabled_source_count: number;
  sources: TrackingSource[];
};

export type TrackingRunItem = {
  run_id: string;
  provider_id: string;
  source_id: string;
  status: string;
  http_status?: number | null;
  snapshot_id?: number | null;
  error?: string | null;
};

export type TrackingRun = {
  run_id: string;
  started_at: string;
  finished_at?: string | null;
  trigger: string;
  status: string;
  provider_count: number;
  source_count: number;
  changed_count: number;
  failed_count: number;
  analysis_mode?: string | null;
  error_summary?: string | null;
  triggered_by?: string | null;
  items: TrackingRunItem[];
};

export type TrackingProposalPayload = {
  summary?: string;
  proposed_fields?: Record<string, unknown>;
  requires_review?: boolean;
  logical_key_hint?: string | null;
};

export type TrackingProposal = {
  id: string;
  provider_id: string;
  change_type: string;
  change_level: string;
  logical_key: string;
  title: string;
  status: string;
  target_op?: string | null;
  payload: TrackingProposalPayload;
  effective_from?: string | null;
  effective_to?: string | null;
  confidence?: number | null;
  analysis_mode?: string | null;
  analysis_model?: string | null;
  prompt_version?: string | null;
  merge_count: number;
  first_seen_at?: string;
  last_seen_at?: string;
  applied_change_id?: string | null;
  decided_by?: string | null;
  decided_at?: string | null;
  decision_reason?: string | null;
  created_at?: string;
  updated_at?: string;
};

export type TrackingEvidence = {
  id: number;
  snapshot_id?: number | null;
  source_id?: string | null;
  url?: string | null;
  excerpt: string;
  observed_at?: string | null;
  is_latest: boolean;
  created_at?: string;
};

export type TrackingRevision = {
  id: number;
  revision: number;
  created_at: string;
  reason: string;
  payload_json: TrackingProposalPayload;
  effective_from?: string | null;
  effective_to?: string | null;
  snapshot_id?: number | null;
};

export type TrackingEvent = {
  id: number;
  ts: string;
  proposal_id?: string | null;
  event: string;
  actor_id?: string | null;
  detail_json: Record<string, unknown>;
};

export type TrackingProposalDetail = {
  sampled_at: string;
  proposal: TrackingProposal;
  evidence: TrackingEvidence[];
  revisions: TrackingRevision[];
  events: TrackingEvent[];
};

export type TrackingOverview = {
  sampled_at: string;
  pending: { total: number; by_type: Record<string, number> };
  latest_proposals: {
    id: string;
    provider_id: string;
    change_type: string;
    change_level: string;
    title: string;
    target_op?: string | null;
    effective_from?: string | null;
    source_id?: string | null;
    source_url?: string | null;
    confidence?: number | null;
    merge_count: number;
    updated_at?: string;
  }[];
  last_run: Omit<TrackingRun, "items"> | null;
};

export const SCOPE_STATUS_LABEL: Record<string, string> = {
  default_on: "默认跟踪",
  explicit_on: "显式开启",
  explicit_off: "显式关闭",
  provider_disabled: "接入方停用",
  no_enabled_endpoints: "无启用接入点",
};
export const SOURCE_KIND_LABEL: Record<string, string> = {
  price: "价格",
  model: "模型",
  product: "产品",
  changelog: "更新日志",
};
export const RUN_STATUS_LABEL: Record<string, string> = {
  running: "运行中",
  completed: "已完成",
  failed: "失败",
};
export const RUN_ITEM_STATUS_LABEL: Record<string, string> = {
  baseline: "基线",
  unchanged: "未变化",
  changed: "已变化",
  failed: "失败",
};
export const PROPOSAL_STATUS_LABEL: Record<string, string> = {
  pending: "待处理",
  applying: "确认中",
  applied: "已生效",
  rejected: "已驳回",
  ignored: "已忽略",
  stale: "已过期",
};
export const CHANGE_TYPE_LABEL: Record<string, string> = {
  price: "价格",
  rule: "规则",
  billing_plan: "订阅套餐",
  credit_pack: "积分包",
  provider_fee: "平台费",
  model: "模型",
  other: "提醒",
};
export const CHANGE_LEVEL_LABEL: Record<string, string> = {
  info: "提示",
  warning: "提醒",
  critical: "重要",
};
export const TRIGGER_LABEL: Record<string, string> = {
  manual: "手动",
  daily: "每日任务",
};

export function scopeStatusLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return SCOPE_STATUS_LABEL[value] ?? value;
}
export function sourceKindLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return SOURCE_KIND_LABEL[value] ?? value;
}
export function runStatusLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return RUN_STATUS_LABEL[value] ?? value;
}
export function runItemStatusLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return RUN_ITEM_STATUS_LABEL[value] ?? value;
}
export function proposalStatusLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return PROPOSAL_STATUS_LABEL[value] ?? value;
}
export function changeTypeLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return CHANGE_TYPE_LABEL[value] ?? value;
}
export function changeLevelLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return CHANGE_LEVEL_LABEL[value] ?? value;
}
export function triggerLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return TRIGGER_LABEL[value] ?? value;
}

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

async function call<T>(
  url: string,
  method = "GET",
  body?: unknown,
  confirmToken?: string,
  extraHeaders?: Record<string, string>,
): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
    ...confirmHeaders(confirmToken),
    ...(extraHeaders ?? {}),
  };
  const payload = body !== undefined ? JSON.stringify(body) : undefined;
  const res = await fetch(BASE + url, { method, headers, body: payload });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const text = await res.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = null;
  }
  if (!res.ok) {
    const bodyObj = (parsed && typeof parsed === "object" ? parsed : {}) as { error?: string; detail?: string };
    throw new Error(bodyObj.detail || bodyObj.error || `HTTP ${res.status}`);
  }
  return parsed as T;
}

export function fetchTrackingOverview(): Promise<TrackingOverview> {
  return call<TrackingOverview>("/api/tracking/overview");
}

export function fetchTrackingProviders(): Promise<{ sampled_at: string; providers: TrackingProvider[] }> {
  return call<{ sampled_at: string; providers: TrackingProvider[] }>("/api/tracking/providers");
}

export function setTrackingProvider(providerId: string, enabled: boolean): Promise<{ ok: boolean; provider: TrackingProvider }> {
  return call<{ ok: boolean; provider: TrackingProvider }>(
    `/api/tracking/providers/${encodeURIComponent(providerId)}`,
    "PUT",
    { enabled }
  );
}

export function updateTrackingSource(
  providerId: string,
  sourceId: string,
  patch: Record<string, unknown>
): Promise<{ ok: boolean; source: TrackingSource }> {
  return call<{ ok: boolean; source: TrackingSource }>(
    `/api/tracking/providers/${encodeURIComponent(providerId)}/sources/${encodeURIComponent(sourceId)}`,
    "PUT",
    patch
  );
}

export function createTrackingSource(
  providerId: string,
  source: Record<string, unknown>
): Promise<{ ok: boolean; source: TrackingSource }> {
  return call<{ ok: boolean; source: TrackingSource }>(
    `/api/tracking/providers/${encodeURIComponent(providerId)}/sources`,
    "POST",
    source
  );
}

export function fetchTrackingRuns(limit = 50): Promise<{ sampled_at: string; runs: TrackingRun[] }> {
  return call<{ sampled_at: string; runs: TrackingRun[] }>(`/api/tracking/runs?limit=${limit}`);
}

export type TrackingRunFilter = { provider_id?: string; source_id?: string };

export function triggerTrackingRun(filter?: TrackingRunFilter, confirmToken?: string): Promise<Record<string, unknown>> {
  const body: Record<string, string> = {};
  if (filter?.provider_id) body.provider_id = filter.provider_id;
  if (filter?.source_id) body.source_id = filter.source_id;
  return call<Record<string, unknown>>("/api/tracking/run", "POST", body, confirmToken);
}

/** M15.10 手动重试单个数据源：只抓该来源。 */
export function retryTrackingSource(
  providerId: string,
  sourceId: string,
  confirmToken?: string,
): Promise<Record<string, unknown>> {
  return call<Record<string, unknown>>(
    `/api/tracking/providers/${encodeURIComponent(providerId)}/sources/${encodeURIComponent(sourceId)}/retry`,
    "POST",
    undefined,
    confirmToken
  );
}

export function fetchTrackingProposals(params: {
  status?: string;
  change_type?: string;
  provider_id?: string;
  limit?: number;
} = {}): Promise<{ sampled_at: string; proposals: TrackingProposal[]; total: number }> {
  const query = new URLSearchParams();
  if (params.status) query.set("status", params.status);
  if (params.change_type) query.set("change_type", params.change_type);
  if (params.provider_id) query.set("provider_id", params.provider_id);
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  const suffix = query.toString() ? `?${query.toString()}` : "";
  return call<{ sampled_at: string; proposals: TrackingProposal[]; total: number }>(`/api/tracking/proposals${suffix}`);
}

export function fetchTrackingProposalDetail(id: string): Promise<TrackingProposalDetail> {
  return call<TrackingProposalDetail>(`/api/tracking/proposals/${encodeURIComponent(id)}`);
}

export const REVISION_REASON_LABEL: Record<string, string> = {
  initial: "首次发现",
  merge: "合并",
  manual_edit: "人工编辑",
  merge_after_failed_apply: "确认失败后合并",
};

export const TRACKING_EVENT_LABEL: Record<string, string> = {
  discovered: "发现",
  merged: "合并",
  edited: "人工编辑",
  applying: "确认中",
  applied: "已生效",
  apply_failed: "确认失败",
  ignored: "已忽略",
  rejected: "已驳回",
};

export const TARGET_OP_LABEL: Record<string, string> = {
  "price.publish": "发布基础价版本",
  "price_rule.publish": "发布计价规则版本",
  "billing_plan.publish": "发布订阅套餐版本",
  "credit_pack.publish": "发布积分包版本",
  "provider_fee.publish": "发布平台费版本",
  "endpoint.upsert": "预填接入点配置",
};

export function revisionReasonLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return REVISION_REASON_LABEL[value] ?? value;
}

export function trackingEventLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return TRACKING_EVENT_LABEL[value] ?? value;
}

export function targetOpLabel(value: string | null | undefined): string {
  if (!value) return "仅提醒";
  return TARGET_OP_LABEL[value] ?? value;
}

const PRICE_PROPOSAL_TYPES = ["price", "rule", "billing_plan", "credit_pack", "provider_fee"];

/** 价格类提案（影响计价目录）需要 price.write，其余变化（模型 / 提醒 / 接入点）需要 config.write。 */
export function isPriceProposal(changeType: string): boolean {
  return PRICE_PROPOSAL_TYPES.includes(changeType);
}

/** 提案 payload 预填入发布表单：*_json 字段若是 JSON 文本则先解析成对象，解析不了就不带，留给表单默认值。 */
export function proposalPrefill(proposal: TrackingProposal): Record<string, unknown> {
  const raw = (proposal.payload?.proposed_fields ?? {}) as Record<string, unknown>;
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(raw)) {
    if (key.endsWith("_json") && typeof value === "string") {
      try {
        out[key] = JSON.parse(value);
      } catch {
        // 非合法 JSON 文本不预填，留给表单默认值，避免被当成 JSON 字符串再序列化
      }
    } else {
      out[key] = value;
    }
  }
  if (!out.provider_id && proposal.provider_id) out.provider_id = proposal.provider_id;
  if (!out.effective_from && proposal.effective_from) out.effective_from = proposal.effective_from;
  if (!out.effective_to && proposal.effective_to) out.effective_to = proposal.effective_to;
  return out;
}

/** 把模型类提案的拟改字段合成为一个临时 Endpoint，供接入点表单预填（不落库）。 */
export function syntheticEndpoint(proposal: TrackingProposal): Endpoint {
  const pf = proposalPrefill(proposal);
  const providerId = String(pf.provider_id || proposal.provider_id || "");
  const model = String(pf.model_name || pf.model || pf.name || proposal.payload?.logical_key_hint || "");
  return {
    id: String(pf.id || "ep-" + proposal.id.slice(-8)),
    provider_id: providerId,
    model_name: model,
    native_format: String(pf.native_format || "openai_chat"),
    upstream_model: String(pf.upstream_model || model),
    base_url: String(pf.base_url || "https://api.deepseek.com"),
    model_kind: String(pf.model_kind || "chat"),
    priority: typeof pf.priority === "number" ? pf.priority : 100,
    enabled: true,
    model_version: pf.model_version != null ? String(pf.model_version) : null,
    context_window: typeof pf.context_window === "number" ? pf.context_window : null,
    max_output_tokens: typeof pf.max_output_tokens === "number" ? pf.max_output_tokens : null,
    input_modalities: Array.isArray(pf.input_modalities) ? (pf.input_modalities as string[]) : null,
    effort_levels: Array.isArray(pf.effort_levels) ? (pf.effort_levels as string[]) : null,
    effort_default: pf.effort_default != null ? String(pf.effort_default) : null,
  } as unknown as Endpoint;
}

export function updateTrackingProposal(
  id: string,
  updates: Record<string, unknown>
): Promise<TrackingProposalDetail & { ok: boolean }> {
  return call<TrackingProposalDetail & { ok: boolean }>(
    `/api/tracking/proposals/${encodeURIComponent(id)}`,
    "PATCH",
    updates
  );
}

export function ignoreTrackingProposal(
  id: string,
  reason: string,
  confirmToken?: string,
): Promise<TrackingProposalDetail & { ok: boolean }> {
  return call<TrackingProposalDetail & { ok: boolean }>(
    `/api/tracking/proposals/${encodeURIComponent(id)}/ignore`,
    "POST",
    { reason },
    confirmToken
  );
}

export function rejectTrackingProposal(
  id: string,
  reason: string,
  confirmToken?: string,
): Promise<TrackingProposalDetail & { ok: boolean }> {
  return call<TrackingProposalDetail & { ok: boolean }>(
    `/api/tracking/proposals/${encodeURIComponent(id)}/reject`,
    "POST",
    { reason },
    confirmToken
  );
}

