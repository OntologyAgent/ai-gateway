/** 虚拟密钥：管理面只读身份库（GET /api/keys），签发与吊销走变更文档的 key.create / key.revoke。
 *  库里只有哈希：列表永远拿不到明文，明文只在签发成功的那一次响应里出现。 */

export type KeyStatus =
  | "active"
  | "revoked"
  | "expired"
  | "expiry_invalid"
  | "subject_disabled"
  | "org_disabled"
  | "subject_missing"
  | "org_missing";

export type VirtualKey = {
  id: string;
  subject_id: string;
  enabled: boolean;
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

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

/** 网关 identity::SubjectKind 只认这两个值（gateway/src/identity/mod.rs） */
export const subjectKindLabel: Record<string, string> = {
  person: "人",
  agent: "Agent",
};

/** 网关 identity::OrgKind 只认这两个值 */
export const orgKindLabel: Record<string, string> = {
  internal: "内部",
  external: "外部",
};

export const keyStatusLabel: Record<string, string> = {
  active: "启用中",
  revoked: "已吊销",
  expired: "已过期",
  expiry_invalid: "到期时间无效",
  subject_disabled: "主体已停用",
  org_disabled: "组织已停用",
  subject_missing: "主体缺失",
  org_missing: "组织缺失",
};

/** 启用中是绿的；吊销、过期、上级停用、缺失都是灰的（现在不通）；只有到期时间读不出来是黄的（库里的值坏了，要人去看）。 */
export const keyStatusTone: Record<string, "ok" | "pending" | "off"> = {
  active: "ok",
  revoked: "off",
  expired: "off",
  expiry_invalid: "pending",
  subject_disabled: "off",
  org_disabled: "off",
  subject_missing: "pending",
  org_missing: "pending",
};

export function keyStatusText(status: string): string {
  return keyStatusLabel[status] ?? status;
}

/** 近况算不出来的原因。 */
export const usageUnavailableWhy: Record<string, string> = {
  usage_db_not_configured: "管理面没有接用量库",
  usage_db_unreadable: "用量库读不了",
  usage_summary_not_ready: "用量汇总表未建，请先运行 admin migrate --usage",
  usage_summary_rebuild_required: "统计时区已变更：请先重载网关，再运行 admin rebuild-usage-daily 重建日汇总",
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

/** 签发操作：不带编号（网关从变更号推出来）。留空的项不带键。 */

export function keyCreateOp(input: {
  subject_id: string;
  project_id?: string;
  application_id?: string;
  tool_id?: string;
  expires_at?: string;
  note?: string;
  allowed_models?: string[];
}): Record<string, unknown> {
  const op: Record<string, unknown> = { op: "key.create", subject_id: input.subject_id };
  if (input.project_id) op.project_id = input.project_id;
  if (input.application_id) op.application_id = input.application_id;
  if (input.tool_id) op.tool_id = input.tool_id;
  if (input.expires_at) op.expires_at = input.expires_at;
  if (input.note) op.note = input.note;
  if (input.allowed_models && input.allowed_models.length > 0) op.allowed_models = input.allowed_models;
  return op;
}

export async function fetchKeys(): Promise<KeysPayload> {
  const res = await fetch(`${BASE}/api/keys`, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string };
    throw new Error(body.error ?? `HTTP ${res.status}`);
  }
  return (await res.json()) as KeysPayload;
}
