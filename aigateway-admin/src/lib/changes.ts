/** 变更写入：管理面 /api/change/* 与 /api/changes。落库永远在网关二进制里发生。 */
import type { ConfirmInfo } from "@/lib/confirm";

export type ChangeRow = {
  op: string;
  id: string;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
  /** 字段级差异（旧审计行与预览回执）；组织删除新审计写 snapshot/member_impact，不再写 diff。 */
  diff?: Record<string, [unknown, unknown]>;
  /** #481：组织删除的影响清单（阻断引用与随删成员关系影响面）。 */
  org_delete?: OrgDeleteInfo;
};

/** #481：组织删除影响清单条目。 */
export type OrgDeleteTeam = {
  id: string;
  name?: string | null;
  team_alias?: string | null;
  enabled: boolean;
  project_count: number;
};

export type OrgDeleteKey = {
  id: string;
  key_prefix?: string | null;
  key_alias?: string | null;
  enabled: boolean;
};

export type OrgDeleteMember = {
  user_id: string;
  login_name?: string | null;
  display_name?: string | null;
  user_role?: string | null;
  enabled: boolean;
};

export type MemberImpact = {
  count: number;
  members: OrgDeleteMember[];
};

export type OrgDeleteInfo = {
  id: string;
  enabled: boolean;
  blocking: { teams: OrgDeleteTeam[]; keys: OrgDeleteKey[] };
  member_impact: MemberImpact;
};

/** #481：组织删除成功审计里的删除前快照（缺可选列时对应键不出现）。 */
export type OrgDeleteSnapshot = {
  id: string;
  tenant_id?: string | null;
  kind?: string | null;
  enabled?: boolean;
  name?: string | null;
  cost_center?: string | null;
  contact_name?: string | null;
  contact_email?: string | null;
  models?: string[] | null;
};

export type PlanReport = {
  ok: boolean;
  mode: string;
  change_id: string;
  replayed: boolean;
  exit_code: number;
  changes: ChangeRow[];
  errors: string[];
  reload_required: boolean;
  /** 给人看的提示（签发的重放与补完不再返回明文时，在这里说一声）。 */
  notes?: string[];
};

/** 一条改动的差异：多数来源给字段级 diff（字段 → [改前, 改后]）；计价类审计行给的是整行 before / after。 */
export type ChangeDiffEntry = {
  op: string;
  id: string;
  diff?: Record<string, [unknown, unknown]>;
  before?: Record<string, unknown> | null;
  after?: Record<string, unknown> | null;
  /** #484 团队删除 / #481 组织删除成功审计保留的改前快照（团队快照不含 tenant_id）；旧审计行没有这个键。 */
  snapshot?: Record<string, unknown>;
  /** #481：组织删除成功审计的成员关系影响面。 */
  member_impact?: MemberImpact;
  /** #481：预览时的组织删除影响清单。 */
  org_delete?: OrgDeleteInfo;
};

/** 一条审计记录（M9.1）：除变更本身之外，还有分类、数据范围、结果摘要与改前改后。
 * scope 为 null 表示未知（没接用量库时估不出来），[] 表示估过了、近 N 天没有人调过。 */
export type ChangeRecord = {
  change_id: string;
  ts: string;
  actor: string | null;
  source_ip: string | null;
  reason: string | null;
  result: string;
  ops: Record<string, unknown>[];
  category?: string;
  scope?: string[] | null;
  detail?: string;
  changes?: ChangeDiffEntry[];
  /** 审计来源：admin_changes（登记库变更审计）或 admin_auth_events（账号与权限审计，M9.10）。 */
  source?: string;
  /** M15.11：上游跟踪提案生命周期事件（discovered/merged/edited/applying/applied/apply_failed/ignored/rejected）。 */
  event?: string;
  target?: string;
  proposal_id?: string;
  applied_change_id?: string | null;
  provider_id?: string | null;
  title?: string;
  summary?: string;
  source_url?: string | null;
  evidence_excerpt?: string | null;
};

export type Provider = {
  id: string;
  name: string;
  credential_ref: string;
  enabled: boolean;
  endpoint_count: number;
  /** 展示用。老库缺列时接口不带这个键；带了但为 null 表示没设置。 */
  logo?: string | null;
  logo_color?: string | null;
  /** M2.1：模板键（deepseek / dashscope / …），老行没有这一列时接口不带这个键。 */
  type?: string | null;
  website?: string | null;
  api_key_url?: string | null;
  sort_order?: number | null;
  /** 凭证：stored = 库里有密文；NULL = 老行，按 credential_ref 取环境变量。 */
  credential_mode?: string | null;
  /** 给人看的掩码（sk-…mnop）与指纹，永远不是明文。 */
  credential_hint?: string | null;
  credential_fingerprint?: string | null;
};

export type ReloadInfo = { called: boolean; ok: boolean | null; detail: string | null; endpoint_count?: number };

/** M2.8 / M8.2：这份变更会影响谁。密钥和模型在配置上没有绑定，组织与密钥只能从近 N 天的用量里得出。 */
/** 按模型估时四个字段都有；组织改动（下面的 subjects 有值）时只有 org_id，
 *  数量看顶层的 subjects / keys / enabled_keys。 */
export type ImpactOrganization = { org_id: string; org_kind: string | null; keys: number; calls: number };


/** 密钥改动：动到的那一把（签发时还没有前缀）。 */
export type KeyOpImpact = {
  op: string;
  id: string;
  subject_id: string | null;
  /** 吊销前是不是启用中；签发时为 null。 */
  enabled_before: boolean | null;
  key_prefix: string | null;
};

export type ChangeImpactInfo = {
  model_groups: string[];
  window_days: number;
  /** 算不出来时为 false（用量库没接或读不了）——按规矩不给确认。 */
  available: boolean;
  reason: string | null;
  organizations: ImpactOrganization[];
  keys: number;
  /** 组织改动才有：这是数出来的，不是估的。有这个键就按「影响组织」来显示。 */
  subjects?: number;
  /** 组织改动才有：其中启用中的密钥数。 */
  enabled_keys?: number;
  /** 密钥改动才有：动到的每一把（签发、吊销）。有这个键就按「影响密钥」来显示。 */
  key_ops?: KeyOpImpact[];
  /** 组织改动时用量库没接或读不了就是 null，只少一个参考数，不影响能不能确认。 */
  calls: number | null;
};

export type PlanReauth = {
  required: boolean;
  ops: string[];
  ttl_seconds?: number;
};

export type PlanResult = {
  change_id: string;
  exit_code: number;
  report: PlanReport;
  impact?: ChangeImpactInfo;
  /** #235：服务端统一三项投影；缺项时 confirmable=false 且 change_token=null。 */
  confirm?: ConfirmInfo;
  change_token: string | null;
  expires_in?: number;
  /** M9.4：这份计划是否包含需要二次验证的敏感操作。 */
  reauth?: PlanReauth;
};

export type ApplyResult = {
  change_id: string;
  exit_code: number;
  report: PlanReport | null;
  reload: ReloadInfo;
  /** 统计时区变更后自动重载并重建日汇总的结果（#124）；其他变更没有这个字段。 */
  rebuild?: {
    required: boolean;
    attempted: boolean;
    ok: boolean;
    detail: string | null;
    offset_minutes: number | null;
    timezone_label: string | null;
    events: number | null;
  };
  detail?: string;
};

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

async function call(path: string, init?: RequestInit) {
  let res: Response;
  try {
    res = await fetch(BASE + path, {
      ...init,
      headers: { Accept: "application/json", "Content-Type": "application/json", ...(init?.headers ?? {}) },
    });
  } catch (e) {
    throw new Error("管理面不可达：" + (e instanceof Error ? e.message : "network"));
  }
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  return { res, body };
}

function errorOf(res: Response, body: Record<string, unknown>): string {
  return errorTextOf(res, body);
}

/** 统一错误文案：message（接口可读中文原因）优先，其次 detail，再次 error，最后 HTTP 状态码；支持 (body, status) 与 (res, body) 两种调用。 */
export function errorTextOf(body: unknown, status: number): string;
export function errorTextOf(res: Response, body: Record<string, unknown>): string;
export function errorTextOf(first: unknown, second: unknown): string {
  const isResponse = typeof Response !== "undefined" && first instanceof Response;
  const res: { status: number } = isResponse ? (first as Response) : { status: typeof second === "number" ? second : 0 };
  const body = ((isResponse ? second : first) ?? {}) as Record<string, unknown>;
  const message = typeof body.message === "string" ? body.message.trim() : "";
  if (message) return message;
  const detail = body.detail;
  if (typeof detail === "string" && detail) return detail;
  if (typeof body.error === "string") return body.error;
  return "HTTP " + res.status;
}

export async function fetchProviders(): Promise<Provider[]> {
  const { res, body } = await call("/api/providers");
  if (!res.ok) throw new Error(errorOf(res, body));
  return (body.providers ?? []) as Provider[];
}

export type PlanForm = { kind: string; values: Record<string, unknown> };

export async function planChange(
  ops: unknown[],
  reason: string,
  proposalId?: string,
  form?: PlanForm | null
): Promise<PlanResult> {
  const payload: Record<string, unknown> = { ops, reason };
  if (proposalId) payload.proposal_id = proposalId;
  if (form) payload.form = form;
  const { res, body } = await call("/api/change/plan", { method: "POST", body: JSON.stringify(payload) });
  if (!res.ok) throw new Error(errorOf(res, body));
  return body as unknown as PlanResult;
}

/** 422 / 409 也是结构化结果（report.errors 里有原因），只有 5xx 才算异常。 */
/** 签发的明文不走返回值：apply 成功时响应顶层带一个 secret，这里先摘出来交给 onSecret，再返回去掉它的结果。
 *  通用的确认框会把返回的结果留在状态里直到下次打开，明文不能进那里。 */
/** M9.4：敏感操作二次验证——核对当前账号密码，换取绑定这份计划的一次性凭证。
 *  不走 call()：密码错误是 401 invalid_credentials，不是会话失效，不能触发全局登出。 */
export async function reauthForChange(changeToken: string, password: string): Promise<string> {
  let res: Response;
  try {
    res = await fetch(BASE + "/api/auth/reauth", {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ change_token: changeToken, password }),
    });
  } catch (e) {
    throw new Error("管理面不可达：" + (e instanceof Error ? e.message : "network"));
  }
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  if (res.status === 401 && body.error === "unauthenticated") {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const message = typeof body.message === "string" && body.message ? body.message : typeof body.error === "string" ? body.error : "二次验证失败";
    throw new Error(message);
  }
  const token = typeof body.reauth_token === "string" ? body.reauth_token : "";
  if (!token) throw new Error("二次验证没有返回凭证");
  return token;
}

export async function applyChange(changeToken: string, onSecret?: (secret: string) => void, reauthToken?: string): Promise<ApplyResult> {
  const { res, body } = await call("/api/change/apply", {
    method: "POST",
    headers: reauthToken ? { "X-Reauth-Token": reauthToken } : undefined,
    body: JSON.stringify({ change_token: changeToken }),
  });
  if (res.status >= 500) throw new Error(errorOf(res, body));
  // 非报告失败（403 权限/范围拒绝、二次验证失败等）没有 exit_code：把可读原因补进 detail 供确认框展示
  if (!res.ok && typeof body.exit_code !== "number") body.detail = errorTextOf(body, res.status);
  if (typeof body.secret === "string" && body.secret) {
    const secret = body.secret;
    delete body.secret;
    onSecret?.(secret);
  }
  return body as unknown as ApplyResult;
}

export async function fetchChanges(limit = 50, category?: string): Promise<ChangeRecord[]> {
  const query = "/api/changes?limit=" + limit + (category ? "&category=" + encodeURIComponent(category) : "");
  const { res, body } = await call(query);
  if (!res.ok) throw new Error(errorOf(res, body));
  return (body.changes ?? []) as ChangeRecord[];
}

export type SystemConfig = {
  gateway_base_url: string;
  gateway_public_url: string;
  gateway_admin_token_configured: boolean;
  admin_db: { configured: boolean; path: string | null };
  apply_binary: { configured: boolean; path: string | null };
  registry_db: { configured: boolean; path: string | null };
  keys_db: { configured: boolean; path: string | null };
  usage_db: { configured: boolean; path: string | null };
  backup_dirs?: string[];
  session_idle_ttl_seconds: number;
  session_max_ttl_seconds: number;
  max_sessions_per_account: number;
  plan_ttl_seconds: number;
  cookie_secure: boolean;
};

export async function fetchSystemConfig(): Promise<SystemConfig> {
  const { res, body } = await call("/api/system/config");
  if (!res.ok) throw new Error(errorOf(res, body));
  return body as unknown as SystemConfig;
}
