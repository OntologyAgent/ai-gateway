/** 虚拟密钥：管理面只读身份库（GET /api/keys），签发与吊销走变更文档的 key.create / key.revoke。
 *  库里只有哈希：列表永远拿不到明文，明文只在签发成功的那一次响应里出现。 */

export type KeyStatus =
  | "active"
  | "revoked"
  | "blocked"
  | "expiry_invalid"
  | "expired"
  | "service_account_invalid"
  | "key_owner_missing"
  | "team_missing"
  | "project_missing"
  | "project_team_mismatch"
  | "agent_missing"
  | "organization_team_mismatch"
  | "org_missing"
  | "organization_kind_invalid"
  | "tenant_mismatch"
  | "user_missing"
  | "user_disabled"
  | "org_member_missing"
  | "org_member_disabled"
  | "team_member_missing"
  | "team_member_disabled"
  | "team_disabled"
  | "project_disabled"
  | "agent_disabled"
  | "org_disabled";

export type VirtualKey = {
  id: string;
  subject_id: string;
  enabled: boolean;
  blocked?: boolean;
  key_alias?: string | null;
  /** 读取时推导的状态，顺序和网关的判定一致：已吊销 → 已过期 → 主体 → 组织。 */
  status: KeyStatus;
  subject_kind: string | null;
  subject_enabled: boolean | null;
  /** 主体挂的组织在库里找不到时是 null。 */
  org_id: string | null;
  org_kind: string | null;
  org_enabled: boolean | null;
  default_project_id: string | null;
  default_application_id: string | null;
  default_tool_id: string | null;
  /** 下面几个是后加的列：库缺列时接口不带这个键；带了但为 null 表示没设。 */
  subject_name?: string | null;
  org_name?: string | null;
  expires_at?: string | null;
  key_prefix?: string | null;
  created_at?: string | null;
  note?: string | null;
  /** V1.2 M4.7：密钥可用模型清单；缺键/空表示不限制。 */
  allowed_models?: string[] | null;
  /** keys v7 新归属列：旧库接口不带这些键；带了但为 null 表示没有。 */
  user_id?: string | null;
  organization_id?: string | null;
  team_id?: string | null;
  project_id?: string | null;
  agent_id?: string | null;
  is_service_account?: boolean;
  /** 近况：用量库可用时接口才带这几个键。 */
  last_used_at?: string | null;
  month_calls?: number;
  month_tokens_in?: number;
  month_tokens_out?: number;
};

/** 近况能不能算。算不出来不影响密钥列表，只是最后使用时间与本月用量显示「算不出来」。 */
export type KeyUsageInfo = {
  available: boolean;
  reason: string | null;
  window_days: number;
  /** 本月是哪个月（统计时区的自然月，如 2026-12）。 */
  month: string;
  timezone_offset_minutes?: number;
  timezone_label?: string;
};

export type KeysPayload = { sampled_at: string; keys: VirtualKey[]; usage?: KeyUsageInfo };

export type KeyDetailPayload = {
  sampled_at: string;
  key: VirtualKey;
  usage?: KeyUsageInfo;
  timeline: import("@/lib/identity").TimelineEvent[];
};

const BASE = (import.meta as { env?: Record<string, string> }).env?.VITE_ADMIN_API_BASE ?? "";

/** 网关 identity::SubjectKind 只认这两个值（gateway/src/identity/mod.rs） */
export const subjectKindLabel: Record<string, string> = {
  person: "人",
  agent: "Agent",
};

/** 主体类型写成中文（旧审计记录与旧密钥兼容展示用）；库里出现不认识的值就原样显示。 */
export function subjectKindText(kind: string | null | undefined): string {
  return subjectKindLabel[kind ?? ""] ?? kind ?? "未知";
}

/** 网关 identity::OrgKind 只认这两个值 */
export const orgKindLabel: Record<string, string> = {
  internal: "内部",
  external: "外部",
};

/** 状态文案（#250）：25 个状态与后端 server/chat/tools.py 的 STATUS_TEXT 同一映射。 */
export const keyStatusLabel: Record<string, string> = {
  active: "启用中",
  revoked: "已吊销",
  blocked: "已封禁",
  expiry_invalid: "到期时间无效",
  expired: "已过期",
  service_account_invalid: "服务账号归属异常",
  key_owner_missing: "缺少归属",
  team_missing: "团队缺失",
  project_missing: "项目缺失",
  project_team_mismatch: "项目与团队不一致",
  agent_missing: "Agent 缺失",
  organization_team_mismatch: "组织与团队不一致",
  org_missing: "组织缺失",
  organization_kind_invalid: "组织类型不受支持",
  tenant_mismatch: "租户不一致",
  user_missing: "用户缺失",
  user_disabled: "用户已停用",
  org_member_missing: "非组织成员",
  org_member_disabled: "组织成员关系已停用",
  team_member_missing: "非团队成员",
  team_member_disabled: "团队成员关系已停用",
  team_disabled: "团队已停用",
  project_disabled: "项目已停用",
  agent_disabled: "Agent 已停用或已隔离",
  org_disabled: "组织已停用",
};

/** 启用中是绿的；已封禁是红的（可解封，与不可逆的已吊销区分）；吊销、过期、停用是灰的；到期无效、缺失与不一致是黄的。 */
export const keyStatusTone: Record<string, "ok" | "pending" | "off" | "danger"> = {
  active: "ok",
  revoked: "off",
  blocked: "danger",
  expiry_invalid: "pending",
  expired: "off",
  service_account_invalid: "pending",
  key_owner_missing: "pending",
  team_missing: "pending",
  project_missing: "pending",
  project_team_mismatch: "pending",
  agent_missing: "pending",
  organization_team_mismatch: "pending",
  org_missing: "pending",
  organization_kind_invalid: "pending",
  tenant_mismatch: "pending",
  user_missing: "pending",
  user_disabled: "off",
  org_member_missing: "pending",
  org_member_disabled: "off",
  team_member_missing: "pending",
  team_member_disabled: "off",
  team_disabled: "off",
  project_disabled: "off",
  agent_disabled: "off",
  org_disabled: "off",
};

export type KeyTypeFilter = "personal" | "team_member" | "team" | "service_account" | "agent";

export type KeyFilter = {
  user?: string;
  team?: string;
  org?: string;
  project?: string;
  agent?: string;
  service_account?: boolean;
  type?: KeyTypeFilter;
  status?: KeyStatus;
};

export const keyTypeLabel: Record<string, string> = {
  personal: "个人",
  team_member: "团队成员",
  team: "团队",
  service_account: "服务账号",
  agent: "Agent",
  unknown: "其它",
};

export function keyTypeText(type: string | null | undefined): string {
  return keyTypeLabel[type ?? ""] ?? type ?? "其它";
}

/** 密钥归属类型：服务账号优先；否则按 user+team / agent 判定，空串按已填（与网关 optional_text 一致），认不出返回 unknown。 */
export function keyTypeOf(key: Pick<VirtualKey, "user_id" | "team_id" | "agent_id" | "is_service_account">): KeyTypeFilter | "unknown" {
  if (key.is_service_account) return "service_account";
  if (key.agent_id != null) return "agent";
  if (key.team_id != null && key.user_id == null) return "team";
  if (key.user_id != null && key.team_id != null && key.agent_id == null) return "team_member";
  if (key.user_id != null && key.team_id == null && key.agent_id == null) return "personal";
  return "unknown";
}

/** 组装 /api/keys 查询串：空值跳过，布尔转 true/false；status 单选，空值不带。 */
export function keysQueryString(filter: KeyFilter): string {
  const params = new URLSearchParams();
  for (const name of ["user", "team", "org", "project", "agent", "type", "status"] as const) {
    const value = filter[name as keyof KeyFilter];
    if (typeof value === "string" && value) params.set(name, value);
  }
  if (typeof filter.service_account === "boolean") {
    params.set("service_account", filter.service_account ? "true" : "false");
  }
  const query = params.toString();
  return query ? "?" + query : "";
}

export function keyStatusText(status: string): string {
  return keyStatusLabel[status] ?? status;
}

/** Agent 详情里名下密钥的状态：密钥自身未启用优先显示已停用，其余再按 Agent 隔离/停用派生。 */
export function agentKeyStatusText(
  key: Pick<VirtualKey, "enabled" | "status">,
  agent: { enabled: boolean; kill_switch: boolean },
): string {
  if (!key.enabled) return "已停用";
  if (agent.kill_switch) return "因 Agent 隔离不可用";
  if (!agent.enabled) return "因 Agent 停用不可用";
  return keyStatusText(key.status);
}

/** Agent 详情「当前可用密钥」：密钥自身启用且状态为 active，同时 Agent 启用且未隔离。 */
export function agentAvailableKeyCount(
  keys: Pick<VirtualKey, "enabled" | "status">[],
  agent: { enabled: boolean; kill_switch: boolean },
): number {
  if (!agent.enabled || agent.kill_switch) return 0;
  return keys.filter((key) => key.enabled && key.status === "active").length;
}

/** 状态卡片的说明文字：按有效状态解释，不再只看 enabled 标志。 */
export function keyStatusHint(status: string): string {
  if (status === "active") return "密钥启用中";
  if (status === "revoked") return "密钥已吊销";
  if (status === "blocked") return "已临时封禁，解封后恢复";
  if (status === "expired") return "已过到期时间";
  if (status === "expiry_invalid") return "到期时间写法无效，按失败关闭";
  if (status === "tenant_mismatch") return "密钥租户与归属对象不一致，按失败关闭";
  if (status === "organization_kind_invalid") return "有效组织类型不受支持（只认 internal / external）";
  return "当前不可用：" + keyStatusText(status);
}

/** 详情页封禁 / 解封入口（#270）：仅启用中可封禁、仅已封禁可解封；其余状态禁用并说明原因。 */
export function keyBlockControl(key: Pick<VirtualKey, "status">): {
  op: "key.block" | "key.unblock";
  allowed: boolean;
  reason: string;
} {
  if (key.status === "active") {
    return { op: "key.block", allowed: true, reason: "" };
  }
  if (key.status === "blocked") {
    return { op: "key.unblock", allowed: true, reason: "" };
  }
  const reason =
    key.status === "revoked"
      ? "密钥已吊销，不能封禁或解封"
      : `密钥当前不是启用中（${keyStatusText(key.status)}），不能封禁或解封`;
  return { op: "key.block", allowed: false, reason };
}

/** 近况算不出来的原因。 */
export const usageUnavailableWhy: Record<string, string> = {
  usage_db_not_configured: "管理面没有接用量库",
  usage_db_unreadable: "用量库读不了",
  usage_summary_not_ready: "用量汇总表未建，请先运行 admin migrate --usage",
  usage_summary_rebuild_required: "统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建",
  too_many_keys_for_usage_lookup: "密钥太多，这次没算",
};

/** 协调世界时的时间戳（2026-12-31T15:59:59Z）按浏览器本地时区显示到分钟；读不出来就原样显示。 */
export function fmtTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate()) + " " + pad(date.getHours()) + ":" + pad(date.getMinutes())
  );
}

/** 同一年的时间省掉年份（12-13 09:14），列表里省地方；跨年的照常带年份。读不出来就原样显示。 */
export function fmtTimeShort(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  const sameYear = date.getFullYear() === new Date().getFullYear();
  const day = pad(date.getMonth() + 1) + "-" + pad(date.getDate());
  const time = pad(date.getHours()) + ":" + pad(date.getMinutes());
  return sameYear ? day + " " + time : date.getFullYear() + "-" + day + " " + time;
}

/** 可用模型名单文本拆分：英文或中文逗号分隔、逐项去空白并丢弃空项；保留重复项交校验层指名拒绝。 */
export function splitAllowedModels(text: string): string[] {
  return text.split(/[,，]/).map((item) => item.trim()).filter(Boolean);
}

/** 空名单或含 * 通配都表示不限制可用模型。 */
export function isAllowedModelsUnrestricted(models: string[] | null | undefined): boolean {
  if (!models || models.length === 0) return true;
  return models.includes("*");
}

/** 详情页可用模型展示：不受限显示「不限制」，否则顿号连接。 */
export function allowedModelsDetailText(models: string[] | null | undefined): string {
  if (isAllowedModelsUnrestricted(models)) return "不限制";
  return (models ?? []).join("、");
}

/** 列表可用模型展示：不受限返回空串，否则「模型限制：a,b」。 */
export function allowedModelsListText(models: string[] | null | undefined): string {
  if (isAllowedModelsUnrestricted(models)) return "";
  return "模型限制：" + (models ?? []).join(",");
}

/** 按密钥行推断到期能力：后端缺可选列时省略 expires_at 键，带键（含 null=永不过期）即支持；无行数据时未知。 */
export function inferExpirySupportedFromKeys(
  rows: Pick<VirtualKey, "expires_at">[] | null | undefined,
): boolean | null {
  if (!Array.isArray(rows) || rows.length === 0) return null;
  return rows.some((row) => row && row.expires_at !== undefined);
}

/** 到期能力判定：探测明确成功时以网关报告为准；探测被拒/失败（如绑定角色无 system.read）时不误报缺列，回退按密钥行推断。 */
export function resolveExpirySupported(
  schemaState:
    | { kind?: string; info?: { keys?: { gateway_sees?: Record<string, boolean> } } }
    | null
    | undefined,
  rows: Pick<VirtualKey, "expires_at">[] | null | undefined,
): boolean | null {
  if (schemaState?.kind === "ok") {
    const seen = schemaState.info?.keys?.gateway_sees?.expires_at;
    if (typeof seen === "boolean") return seen;
  }
  return inferExpirySupportedFromKeys(rows);
}

/** 签发操作：不带编号（网关从变更号推出来）。留空的项不带键。 */

export function keyCreateOp(input: {
  user_id?: string;
  team_id?: string;
  organization_id?: string;
  agent_id?: string;
  service_account?: boolean;
  project_id?: string;
  application_id?: string;
  tool_id?: string;
  expires_at?: string;
  note?: string;
  key_alias?: string;
  allowed_models?: string[];
}): Record<string, unknown> {
  const op: Record<string, unknown> = { op: "key.create" };
  if (input.user_id) op.user_id = input.user_id;
  if (input.team_id) op.team_id = input.team_id;
  if (input.organization_id) op.organization_id = input.organization_id;
  if (input.agent_id) op.agent_id = input.agent_id;
  if (input.service_account) op.service_account = true;
  if (input.project_id) op.project_id = input.project_id;
  if (input.application_id) op.application_id = input.application_id;
  if (input.tool_id) op.tool_id = input.tool_id;
  if (input.expires_at) op.expires_at = input.expires_at;
  if (input.note) op.note = input.note;
  if (input.key_alias) op.key_alias = input.key_alias;
  if (input.allowed_models && input.allowed_models.length > 0) op.allowed_models = input.allowed_models;
  return op;
}

/** 密钥读取接口错误：带服务端错误码与可读中文原因，页面按 code 映射错误态而非展示原始码。 */
export class KeyApiError extends Error {
  code: string;
  status: number;
  detail?: string;

  constructor(code: string, message: string, status: number, detail?: string) {
    super(message);
    this.name = "KeyApiError";
    this.code = code;
    this.status = status;
    this.detail = detail;
  }
}

const KEY_ERROR_TEXT: Record<string, string> = {
  invalid_parameters: "筛选参数不合法",
  key_not_found: "未找到该密钥，或当前账号无权查看",
  keys_store_not_configured: "管理面没有接身份库",
  keys_unreadable: "身份库读不了",
  identity_model_not_ready: "身份库缺少新身份模型表",
};

function keyErrorFromResponse(status: number, body: { error?: string; detail?: string }): KeyApiError {
  const code = body.error ?? "http_" + status;
  const detail = typeof body.detail === "string" && body.detail.trim() ? body.detail.trim() : undefined;
  const message =
    code === "invalid_parameters" && detail
      ? detail
      : detail ?? KEY_ERROR_TEXT[code] ?? "请求失败（HTTP " + status + "）";
  return new KeyApiError(code, message, status, detail);
}

export async function fetchKeyDetail(id: string): Promise<KeyDetailPayload> {
  const res = await fetch(`${BASE}/api/keys/${encodeURIComponent(id)}`, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new KeyApiError("unauthorized", "会话已失效", 401);
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string };
    throw keyErrorFromResponse(res.status, body);
  }
  return (await res.json()) as KeyDetailPayload;
}

export async function fetchKeys(filter: KeyFilter = {}): Promise<KeysPayload> {
  const res = await fetch(`${BASE}/api/keys${keysQueryString(filter)}`, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new KeyApiError("unauthorized", "会话已失效", 401);
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string };
    throw keyErrorFromResponse(res.status, body);
  }
  return (await res.json()) as KeysPayload;
}
