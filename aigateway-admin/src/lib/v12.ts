/** V1.2 管理面接口：模型组 / 配额 / 路由策略 / 被拒记录 / 告警通知 / 找回密码。 */
import { confirmHeaders } from "@/lib/confirm";

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(init?.body ? { "Content-Type": "application/json" } : {}),
    ...((init?.headers as Record<string, string> | undefined) ?? {}),
  };
  const res = await fetch(BASE + path, { ...init, headers });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  if (!res.ok) {
    const detail = body.detail ?? body.message ?? body.error;
    throw new Error(typeof detail === "string" ? detail : `请求失败（HTTP ${res.status}）`);
  }
  return body as T;
}

export type OrgOption = { id: string; name?: string | null; enabled: boolean };
export type ModelGroupRow = {
  id: string;
  display_name: string | null;
  description: string | null;
  published: boolean;
  default_context_window: number | null;
  default_max_output_tokens: number | null;
  sort_strategy: string;
  sort_order: number | null;
  visibility_mode: string;
  visible_orgs: string[];
  configured: boolean;
  endpoint_count: number;
};
export type ModelGroupsPayload = { sampled_at: string; model_groups: ModelGroupRow[]; organizations: OrgOption[] };

export type QuotaUsage = { requests: number; tokens: number; spent_micros: number; unpriced_tokens: number };

export type QuotaPolicyRow = {
  scope_kind: "org" | "project" | "key" | string;
  scope_id: string;
  period: string;
  max_amount_micros: number | null;
  max_tokens: number | null;
  max_requests: number | null;
  rpm: number | null;
  tpm: number | null;
  concurrency: number | null;
  limit_mode: string;
  overage_action: string;
  reason: string;
  /** 用量不可读时为 null（不伪造 0）；可读时与既有字段一致。 */
  usage: QuotaUsage | null;
  /** 用量读取状态：ok / unavailable（#480）。 */
  usage_status?: string;
  usage_reason?: string | null;
  usage_reason_text?: string | null;
  used_percent: number | null;
  remaining?: { requests: number | null; tokens: number | null; spent_micros: number | null } | null;
  over_by?: { requests: number; tokens: number; spent_micros: number } | null;
  /** 按当前周期已用速率估算的预计耗尽时间（ISO UTC）；无上限 / 零用量 / 不会耗尽时为 null。 */
  expected_exhaust_at?: string | null;
  /** 触发预计耗尽的主要维度：requests / tokens / spent_micros；无估算时为 null。 */
  expected_exhaust_dimension?: string | null;
};
export type QuotasPayload = {
  sampled_at: string;
  policies: QuotaPolicyRow[];
  note?: string;
  /** 策略读取状态：ok / unavailable（#480）。 */
  read_status?: string;
  read_reason?: string | null;
  read_reason_text?: string | null;
};
export type RoutingPayload = {
  sampled_at: string;
  available: boolean;
  routing: { failover_enabled: boolean; allow_cross_provider: boolean; candidate_order: string[] };
  timing: { connect_timeout_ms: number; headers_timeout_ms: number; max_retries: number };
  circuit: { failure_threshold: number; open_cooldown_ms: number; half_open_successes: number; half_open_permits: number };
  endpoints: { id: string; provider_id: string; model_name: string; native_format: string; priority: number; enabled: boolean }[];
};
export type PreviewSnapshot = {
  loaded_at: string | null;
  in_sync: boolean;
  needs_reload: boolean;
  changed_categories: string[];
  db_error_text: string | null;
};
export type PreviewResult = {
  model: string;
  entry_format?: string;
  mode?: string;
  selected_endpoint_id: string | null;
  reason: string;
  reason_text: string;
  visible?: boolean;
  failover_enabled?: boolean;
  allow_cross_provider?: boolean;
  snapshot?: PreviewSnapshot | null;
  candidates?: {
    endpoint_id: string;
    provider: string;
    native_format: string;
    upstream_model: string;
    priority: number;
    circuit_state: string;
    selected: boolean;
    blocked_reason: string | null;
    blocked_reason_text?: string | null;
  }[];
};

export type DeniedRow = {
  id: number;
  ts: string;
  request_id: string;
  path: string;
  status_code: number;
  reason: string;
  key_prefix: string | null;
  source_ip: string | null;
  client_id: string | null;
  detail: string | null;
};

export type AlertChannel = {
  id: string;
  kind: string;
  name: string;
  config: Record<string, unknown>;
  enabled: boolean;
  created_at: string;
  updated_at: string;
};
export type AlertRule = {
  id: string;
  kind: string;
  name: string;
  enabled: boolean;
  config: Record<string, unknown>;
  config_summary: string;
  channel_ids: string[];
  recipients: string[];
  subscriber_roles: string[];
  updated_by: string | null;
  updated_at: string;
};
export type AlertSilence = {
  id: string;
  reason: string;
  starts_at: string;
  ends_at: string;
  kinds: string[];
  created_by: string | null;
  created_at: string;
};
export type AlertEvent = {
  id: number;
  ts: string;
  rule_id: string | null;
  kind: string;
  severity: string;
  title: string;
  detail: Record<string, unknown>;
  detail_summary: string;
  status: string;
  acknowledged_by: string | null;
  acknowledged_at: string | null;
};
export type AlertDelivery = {
  id: number;
  ts: string;
  event_id: number | null;
  channel_id: string | null;
  channel_kind: string | null;
  target: string | null;
  ok: boolean;
  attempts: number;
  error: string | null;
};
export type AlertsPayload = {
  sampled_at: string;
  rules: AlertRule[];
  channels: AlertChannel[];
  silences: AlertSilence[];
  events: AlertEvent[];
  deliveries: AlertDelivery[];
  rule_kinds: string[];
  channel_kinds: string[];
};

export function fetchModelGroups(): Promise<ModelGroupsPayload> {
  return request("/api/model-groups");
}
export function fetchQuotas(): Promise<QuotasPayload> {
  return request("/api/quotas");
}
export function syncQuotaSpend(): Promise<{ synced: number }> {
  return request("/api/quotas/sync-spend", { method: "POST", body: "{}" });
}
export function fetchRoutingPolicy(): Promise<RoutingPayload> {
  return request("/api/routing-policy");
}
export function previewRoute(body: Record<string, unknown>): Promise<PreviewResult> {
  return request("/api/routes/preview", { method: "POST", body: JSON.stringify(body) });
}
export function fetchDeniedRequests(status?: number | null): Promise<{ sampled_at: string; rejected: DeniedRow[] }> {
  const query = status ? "?status_code=" + status + "&limit=200" : "?limit=200";
  return request("/api/denied-requests" + query);
}

export function fetchAlerts(): Promise<AlertsPayload> {
  return request("/api/alerts?limit=200");
}
export function saveAlertChannel(body: Record<string, unknown>, confirmToken?: string): Promise<{ channel: AlertChannel }> {
  return request("/api/alerts/channels", {
    method: "POST",
    body: JSON.stringify(body),
    headers: confirmHeaders(confirmToken),
  });
}
export function saveAlertRule(body: Record<string, unknown>, confirmToken?: string): Promise<{ rule: AlertRule }> {
  return request("/api/alerts/rules", {
    method: "POST",
    body: JSON.stringify(body),
    headers: confirmHeaders(confirmToken),
  });
}
export function createAlertSilence(body: Record<string, unknown>, confirmToken?: string): Promise<{ silence: AlertSilence }> {
  return request("/api/alerts/silences", {
    method: "POST",
    body: JSON.stringify(body),
    headers: confirmHeaders(confirmToken),
  });
}
export function endAlertSilence(id: string, confirmToken?: string): Promise<{ ok: boolean }> {
  return request("/api/alerts/silences/" + encodeURIComponent(id) + "/end", {
    method: "POST",
    body: "{}",
    headers: confirmHeaders(confirmToken),
  });
}
export function evaluateAlerts(confirmToken?: string): Promise<{ created: AlertEvent[]; evaluated: number }> {
  return request("/api/alerts/evaluate", {
    method: "POST",
    body: "{}",
    headers: confirmHeaders(confirmToken),
  });
}
export function ackAlert(id: number, confirmToken?: string): Promise<{ event: AlertEvent }> {
  return request("/api/alerts/events/" + id + "/ack", {
    method: "POST",
    body: "{}",
    headers: confirmHeaders(confirmToken),
  });
}

export const RULE_KIND_LABEL: Record<string, string> = {
  quota_threshold: "配额阈值",
  cost_anomaly: "成本异常",
  upstream_failure: "上游故障",
  credential_expiry: "凭证到期",
  security: "安全通知",
  onboarding_failure: "入驻任务失败",
  tracking_failure: "上游跟踪失败",
};
export const CHANNEL_KIND_LABEL: Record<string, string> = {
  webhook: "Webhook",
  feishu: "飞书",
  wecom: "企业微信",
  email: "邮件",
};
export const DENY_REASON_LABEL: Record<string, string> = {
  malformed_authorization: "Authorization 格式错误",
  unknown_key: "密钥不存在",
  key_disabled: "密钥已吊销",
  key_expired: "密钥已过期",
  key_expiry_invalid: "到期时间无效",
  subject_missing: "主体缺失",
  subject_disabled: "主体已停用",
  organization_missing: "组织缺失",
  organization_disabled: "组织已停用",
  tenant_mismatch: "租户不一致",
  store_unavailable: "身份库不可用",
  invalid_static_token: "静态令牌错误",
  body_too_large: "请求体超限",
  unsupported_encoding: "内容编码不支持",
  decompression_ratio: "解压比超限",
  quota_exceeded: "配额超限",
  rate_limited: "速率限制",
};

export type McpPolicy = {
  allowed_origins: string[];
  max_tool_rounds: number;
  request_timeout_ms: number;
  max_retries: number;
  failure_threshold: number;
  open_cooldown_ms: number;
  half_open_successes: number;
  half_open_permits: number;
};

export type McpCredentialMeta = {
  origin: string;
  hint: string;
  fingerprint: string;
  updated_at: string;
  configured: boolean;
};

export type McpPolicyPayload = {
  sampled_at: string;
  policy: McpPolicy;
  defaults: McpPolicy;
  credentials: McpCredentialMeta[];
};

export async function fetchMcpPolicy(): Promise<McpPolicyPayload> {
  return request<McpPolicyPayload>("/api/mcp-policy");
}
