/** 新身份模型只读接口：用户（/api/users）、团队（/api/teams）、项目（/api/projects）与详情时间线。 */

export type IdentityKind = "internal" | "external";

export type OrgMembership = {
  organization_id: string;
  organization_name?: string | null;
  user_role: string;
  enabled: boolean;
};

export type TeamMembership = {
  team_id: string;
  team_name?: string | null;
  role: string;
  enabled: boolean;
};

export type IdentityKey = {
  id: string;
  subject_id: string;
  enabled: boolean;
  user_id?: string | null;
  organization_id?: string | null;
  team_id?: string | null;
  project_id?: string | null;
  agent_id?: string | null;
  is_service_account?: boolean;
  /** 读取时推导的状态（#250）：与 /api/keys 的 status 同一口径。 */
  status: string;
};

export type IdentityUser = {
  id: string;
  tenant_id: string;
  kind: string;
  login_name?: string | null;
  display_name?: string | null;
  enabled: boolean;
  status: string;
  org_ids: string[];
  team_ids: string[];
  key_count: number;
  enabled_key_count: number;
};

export type IdentityTeam = {
  id: string;
  tenant_id: string;
  organization_id: string | null;
  organization_name?: string | null;
  name?: string | null;
  team_alias?: string | null;
  description?: string | null;
  models?: string[] | null;
  enabled: boolean;
  member_count: number;
  project_count: number;
  key_count: number;
};

export type IdentityAgent = {
  id: string;
  tenant_id: string;
  name?: string | null;
  enabled: boolean;
  kill_switch: boolean;
  key_count: number;
  enabled_key_count: number;
};

export type IdentityProject = {
  id: string;
  tenant_id: string;
  team_id: string | null;
  team_name?: string | null;
  organization_id?: string | null;
  project_alias?: string | null;
  name?: string | null;
  description?: string | null;
  models?: string[] | null;
  enabled: boolean;
  key_count: number;
};

export type ScopeUsageStat = {
  requests: number;
  tokens: number;
  spent_micros: number;
  unpriced_tokens: number;
};

export type AgentDetailPayload = {
  sampled_at: string;
  agent: IdentityAgent;
  keys: IdentityKey[];
  usage?: ScopeUsageStat;
  timeline: TimelineEvent[];
};

export type TimelineEvent = {
  source: string;
  ts?: string | null;
  change_id?: string;
  category?: string;
  actor?: string | null;
  reason?: string | null;
  result?: string | null;
  ops?: string[];
  event?: string;
  actor_id?: string | null;
  method?: string | null;
  request_id?: string;
  model?: string | null;
  status_code?: number | null;
  tokens_in?: number | null;
  tokens_out?: number | null;
};

export type UserDetailPayload = {
  sampled_at: string;
  user: IdentityUser;
  organizations: OrgMembership[];
  teams: TeamMembership[];
  keys: IdentityKey[];
  timeline: TimelineEvent[];
};

export type TeamMemberBudget = {
  period: string;
  max_requests: number | null;
  max_tokens: number | null;
  max_amount_micros: number | null;
  usage: ScopeUsageStat | null;
  used_percent: number | null;
  remaining: { requests: number | null; tokens: number | null; spent_micros: number | null } | null;
  over_by: { requests: number; tokens: number; spent_micros: number } | null;
};

export type TeamDetailPayload = {
  sampled_at: string;
  team: IdentityTeam;
  members: {
    user_id: string;
    role: string;
    enabled: boolean;
    login_name?: string | null;
    display_name?: string | null;
    spend_micros: number | null;
    spend_period: string;
    spend_state: string;
    unpriced_tokens: number;
    budget_state: string;
    budget: TeamMemberBudget | null;
  }[];
  projects: IdentityProject[];
  keys: IdentityKey[];
  timeline: TimelineEvent[];
};

export type ProjectDetailPayload = {
  sampled_at: string;
  project: IdentityProject;
  keys: IdentityKey[];
  timeline: TimelineEvent[];
};

const BASE = (import.meta as { env?: Record<string, string> }).env?.VITE_ADMIN_API_BASE ?? "";

async function getJson<T>(path: string): Promise<T> {
  const res = await fetch(BASE + path, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string };
    const error = new Error(body.detail || body.error || `HTTP ${res.status}`) as Error & {
      code?: string;
      detail?: string;
    };
    error.code = body.error;
    error.detail = body.detail;
    throw error;
  }
  return (await res.json()) as T;
}

/** 读不了身份库等身份接口错误码的文案映射：[标题, 怎么办]；未知错误码返回 null。 */
const IDENTITY_ERRORS: Record<string, [string, string]> = {
  keys_store_not_configured: [
    "管理面没有接身份库",
    "把 GATEWAY_KEYS_SQLITE_PATH 指向网关用的身份库，刷新后重试。",
  ],
  keys_unreadable: ["身份库读不了", "检查身份库文件是否存在、管理面是否有读权限。"],
  identity_model_not_ready: [
    "身份模型尚未迁移",
    "身份库缺少新身份模型表或列，先运行 admin migrate --keys <path> 补齐。",
  ],
  user_not_found: ["未找到该用户", "该用户不存在，或当前账号无权查看。"],
  organization_not_found: ["未找到该组织", "未找到该组织，或当前账号无权查看。"],
  team_not_found: ["未找到该团队", "该团队不存在，或当前账号无权查看。"],
  agent_not_found: ["未找到该 Agent", "该 Agent 不存在，或当前账号无权查看。"],
};

export function identityErrorText(code: string | null | undefined): [string, string] | null {
  if (!code) return null;
  return IDENTITY_ERRORS[code] ?? null;
}

/** 组装查询串：空值跳过，键值都做 URL 编码。 */
export function identityQueryString(params: Record<string, string | null | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (typeof value === "string" && value) search.set(key, value);
  }
  const query = search.toString();
  return query ? "?" + query : "";
}

export type UserFilter = { org?: string; team?: string; status?: string; q?: string };
export type TeamFilter = { org?: string; member?: string; q?: string };
export type ProjectFilter = { team?: string; q?: string };
export type AgentFilter = { q?: string };

export async function fetchUsers(filter: UserFilter = {}) {
  return getJson<{ sampled_at: string; users: IdentityUser[] }>(
    "/api/users" + identityQueryString({ org: filter.org, team: filter.team, status: filter.status, q: filter.q }),
  );
}

export async function fetchUserDetail(id: string) {
  return getJson<UserDetailPayload>("/api/users/" + encodeURIComponent(id));
}

export async function fetchAgents(filter: AgentFilter = {}) {
  return getJson<{ sampled_at: string; agents: IdentityAgent[] }>(
    "/api/agents" + identityQueryString({ q: filter.q }),
  );
}

export async function fetchAgentDetail(id: string) {
  return getJson<AgentDetailPayload>("/api/agents/" + encodeURIComponent(id));
}

export async function fetchTeams(filter: TeamFilter = {}) {
  return getJson<{ sampled_at: string; teams: IdentityTeam[] }>(
    "/api/teams" + identityQueryString({ org: filter.org, member: filter.member, q: filter.q }),
  );
}

export async function fetchTeamDetail(id: string) {
  return getJson<TeamDetailPayload>("/api/teams/" + encodeURIComponent(id));
}

export async function fetchProjects(filter: ProjectFilter = {}) {
  return getJson<{ sampled_at: string; projects: IdentityProject[] }>(
    "/api/projects" + identityQueryString({ team: filter.team, q: filter.q }),
  );
}

export async function fetchProjectDetail(id: string) {
  return getJson<ProjectDetailPayload>("/api/projects/" + encodeURIComponent(id));
}

export const identityKindLabel: Record<string, string> = { internal: "内部", external: "外部" };
export const userStatusLabel: Record<string, string> = {
  invited: "待激活",
  active: "启用中",
  disabled: "已停用",
};
export const membershipRoleLabel: Record<string, string> = {
  org_admin: "组织管理员",
  org_member: "组织成员",
  admin: "团队管理员",
  user: "团队成员",
};
export const timelineSourceLabel: Record<string, string> = {
  change: "变更",
  auth: "认证",
  usage: "用量",
};

export function identityKindText(kind: string | null | undefined): string {
  return identityKindLabel[kind ?? ""] ?? kind ?? "未知";
}

export function userStatusText(status: string | null | undefined): string {
  return userStatusLabel[status ?? ""] ?? status ?? "未知";
}

export function membershipRoleText(role: string | null | undefined): string {
  return membershipRoleLabel[role ?? ""] ?? role ?? "未知";
}

export function timelineSourceText(source: string | null | undefined): string {
  return timelineSourceLabel[source ?? ""] ?? source ?? "事件";
}

export function userDisplayName(user: Pick<IdentityUser, "id" | "display_name" | "login_name">): string {
  return user.display_name || user.login_name || user.id;
}

export function agentDisplayName(agent: Pick<IdentityAgent, "id" | "name">): string {
  return agent.name || agent.id;
}

export function agentStatusText(agent: Pick<IdentityAgent, "enabled" | "kill_switch">): string {
  if (agent.kill_switch) return "已隔离";
  return agent.enabled ? "启用中" : "已停用";
}

export const AGENT_ID_RE = /^[a-z0-9_-]{1,64}$/;
export const AGENT_NAME_MAX_CHARS = 64;

/** Agent 编号与名称校验：页面与对话表单同一口径（去首尾空白，名称按字符数算）。 */
export function validateAgentForm({ id, name }: { id: string; name: string }): { id?: string; name?: string } {
  const errors: { id?: string; name?: string } = {};
  if (!AGENT_ID_RE.test(id.trim())) {
    errors.id = "Agent 编号只能用小写字母、数字、- 和 _，最长 64 个字符";
  }
  if (Array.from(name.trim()).length > AGENT_NAME_MAX_CHARS) {
    errors.name = "名称最长 " + AGENT_NAME_MAX_CHARS + " 个字";
  }
  return errors;
}

/** Agent 列表「密钥数（可用/合计）」的可用数：Agent 停用或隔离时为 0。 */
export function agentListAvailableKeyCount(
  agent: Pick<IdentityAgent, "enabled" | "kill_switch" | "enabled_key_count">,
): number {
  if (!agent.enabled || agent.kill_switch) return 0;
  return agent.enabled_key_count;
}

/** 签发密钥时 Agent 选项文案：名称、编号与状态；停用/隔离标注不可签发但仍可选中。 */
export function agentKeyOptionLabel(
  agent: Pick<IdentityAgent, "id" | "name" | "enabled" | "kill_switch">,
): string {
  const display = agent.name ? agentDisplayName(agent) + " · " + agent.id : agent.id;
  if (agent.kill_switch) return display + "（已隔离，不可签发）";
  if (!agent.enabled) return display + "（已停用，不可签发）";
  return display + "（启用中）";
}

/** 签发表单 Agent 归属字段的控件模式：仅不受限账号能读 Agent 清单；读取失败退回手填。 */
export function agentPickerMode(
  scope: string | null | undefined,
  loadFailed: boolean,
): "select" | "input" {
  return scope === "tenant" && !loadFailed ? "select" : "input";
}

/** 时间线按 ts 倒序；没有时间的排最后（保持原相对顺序）。 */
export function sortTimeline<T extends { ts?: string | null }>(events: T[]): T[] {
  return events
    .map((item, index) => ({ item, index }))
    .sort((a, b) => {
      const ta = a.item.ts ?? "";
      const tb = b.item.ts ?? "";
      if (ta === tb) return a.index - b.index;
      if (!ta) return 1;
      if (!tb) return -1;
      return tb.localeCompare(ta);
    })
    .map((entry) => entry.item);
}

export function timelineEventText(event: TimelineEvent): string {
  const source = event.source;
  if (source === "change") {
    const ops = event.ops && event.ops.length > 0 ? event.ops.join("、") : "变更";
    const reason = event.reason ? "：" + event.reason : "";
    return ops + reason;
  }
  if (source === "auth") {
    return (event.event ?? "认证事件") + (event.result ? "（" + event.result + "）" : "");
  }
  if (source === "usage") {
    const status = event.status_code == null ? "" : " · " + event.status_code;
    return (event.model ?? "模型调用") + status;
  }
  return source;
}

export type TrendPoint = { day: string; calls: number; percent: number };

/** 把按天聚合结果整理成趋势条：按日期升序、百分比相对最大值（全 0 时为 0）。 */
export function usageTrendSeries(
  rows: { group: Record<string, string | null>; calls: number }[],
): TrendPoint[] {
  const points = rows
    .map((row) => ({ day: row.group.day ?? "", calls: row.calls }))
    .filter((point) => point.day !== "")
    .sort((a, b) => a.day.localeCompare(b.day));
  const max = Math.max(0, ...points.map((point) => point.calls));
  return points.map((point) => ({
    ...point,
    percent: max > 0 ? Math.round((point.calls / max) * 100) : 0,
  }));
}

export type QuotaScopeRef = { kind: string; id: string; label?: string };

/** 从配额列表里挑出与实体相关的作用域策略（保持后端返回顺序）。 */
export function quotasForScopes<T extends { scope_kind: string; scope_id: string }>(
  policies: T[],
  scopes: QuotaScopeRef[],
): T[] {
  const wanted = new Set(scopes.map((scope) => scope.kind + ":" + scope.id));
  return policies.filter((policy) => wanted.has(policy.scope_kind + ":" + policy.scope_id));
}

/** 配额数值展示：null 继承、-1 不限、0 禁止，其余原样。 */
export function quotaLimitText(value: number | null | undefined): string {
  if (value === null || value === undefined) return "继承";
  if (value === -1) return "不限";
  if (value === 0) return "禁止";
  return String(value);
}
