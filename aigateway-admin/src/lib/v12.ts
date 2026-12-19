/** V1.2 管理面接口：模型组 / 配额 / 路由策略 / 被拒记录 / 告警通知 / 账号绑定 / 找回密码。 */

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(BASE + path, {
    headers: { Accept: "application/json", ...(init?.body ? { "Content-Type": "application/json" } : {}) },
    ...init,
  });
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
  usage: { requests: number; tokens: number; spent_micros: number; unpriced_tokens: number };
  used_percent: number | null;
};
export type QuotasPayload = { sampled_at: string; policies: QuotaPolicyRow[]; note?: string };
export type RoutingPayload = {
  sampled_at: string;
  available: boolean;
  routing: { failover_enabled: boolean; allow_cross_provider: boolean; candidate_order: string[] };
  timing: { connect_timeout_ms: number; headers_timeout_ms: number; max_retries: number };
  circuit: { failure_threshold: number; open_cooldown_ms: number; half_open_successes: number; half_open_permits: number };
  endpoints: { id: string; provider_id: string; model_name: string; native_format: string; priority: number; enabled: boolean }[];
};
export type PreviewResult = {
  model: string;
  entry_format?: string;
  mode?: string;
  selected_endpoint_id: string | null;
  reason: string;
  visible?: boolean;
  failover_enabled?: boolean;
  allow_cross_provider?: boolean;
  candidates?: {
    endpoint_id: string;
    provider: string;
    native_format: string;
    upstream_model: string;
    priority: number;
    circuit_state: string;
    selected: boolean;
    blocked_reason: string | null;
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

export type BindingRow = {
  account_id: string;
  org_id: string;
  scope_kind: string;
  project_ids: string[];
  role: string;
  created_at: string;
  updated_at: string;
  login_name?: string | null;
  display_name?: string | null;
  account_status?: string | null;
  valid?: boolean;
  invalid_reason?: string | null;
  org?: { id: string; name?: string | null; enabled: boolean } | null;
  projects?: { id: string; name?: string | null; enabled: boolean }[];
};
export type BindingsPayload = {
  sampled_at?: string;
  bindings: BindingRow[];
  organizations: OrgOption[];
  projects: OrgOption[];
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
export function saveAlertChannel(body: Record<string, unknown>): Promise<{ channel: AlertChannel }> {
  return request("/api/alerts/channels", { method: "POST", body: JSON.stringify(body) });
}
export function saveAlertRule(body: Record<string, unknown>): Promise<{ rule: AlertRule }> {
  return request("/api/alerts/rules", { method: "POST", body: JSON.stringify(body) });
}
export function createAlertSilence(body: Record<string, unknown>): Promise<{ silence: AlertSilence }> {
  return request("/api/alerts/silences", { method: "POST", body: JSON.stringify(body) });
}
export function endAlertSilence(id: string): Promise<{ ok: boolean }> {
  return request("/api/alerts/silences/" + encodeURIComponent(id) + "/end", { method: "POST", body: "{}" });
}
export function evaluateAlerts(): Promise<{ created: AlertEvent[]; evaluated: number }> {
  return request("/api/alerts/evaluate", { method: "POST", body: "{}" });
}
export function ackAlert(id: number): Promise<{ event: AlertEvent }> {
  return request("/api/alerts/events/" + id + "/ack", { method: "POST", body: "{}" });
}

export function fetchBindings(): Promise<BindingsPayload> {
  return request("/api/auth/bindings");
}
export function saveBinding(accountId: string, body: Record<string, unknown>): Promise<{ binding: BindingRow }> {
  return request("/api/auth/accounts/" + encodeURIComponent(accountId) + "/binding", { method: "POST", body: JSON.stringify(body) });
}
export function removeBinding(accountId: string): Promise<{ ok: boolean }> {
  return request("/api/auth/accounts/" + encodeURIComponent(accountId) + "/binding/remove", { method: "POST", body: "{}" });
}
export function issueResetLink(accountId: string): Promise<{ ok?: boolean; link?: string; expires_at?: string; delivered?: boolean; detail?: string; error?: string }> {
  return request("/api/auth/accounts/" + encodeURIComponent(accountId) + "/reset-link", { method: "POST", body: "{}" });
}

export const RULE_KIND_LABEL: Record<string, string> = {
  quota_threshold: "配额阈值",
  cost_anomaly: "成本异常",
  upstream_failure: "上游故障",
  credential_expiry: "凭证到期",
  security: "安全通知",
};
export const CHANNEL_KIND_LABEL: Record<string, string> = {
  webhook: "Webhook",
  feishu: "飞书",
  wecom: "企业微信",
  email: "邮件",
};
export const ROLE_LABEL: Record<string, string> = {
  org_admin: "组织管理员",
  org_member: "组织成员",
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
