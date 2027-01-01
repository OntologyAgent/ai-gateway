/**
 * Playground 追踪卡纯函数：被拒原因文案与费用估算文案（无 React / 无 DOM）。
 */
import { formatMicrosAmount } from "./money.ts";

export type PlaygroundRejectedRecord = {
  ts: string;
  request_id: string;
  path: string;
  status_code: number;
  reason: string;
  key_prefix: string | null;
  detail: string | null;
};

export type PlaygroundCostEstimate = {
  estimated_cost_micros: number;
  currency: string;
};

export const REJECTION_REASON_LABELS: Record<string, string> = {
  unknown_key: "密钥不存在或无效",
  malformed_authorization: "鉴权头格式错误",
  invalid_static_token: "网关令牌无效",
  store_unavailable: "密钥存储不可用",
  key_disabled: "密钥已吊销或停用",
  key_blocked: "密钥已封禁",
  key_expired: "密钥已过期",
  key_expiry_invalid: "密钥到期时间格式错误",
  key_owner_missing: "密钥缺少归属",
  service_account_invalid: "服务账号配置不合法",
  organization_missing: "组织不存在",
  organization_disabled: "组织已停用",
  organization_kind_invalid: "组织类型不合法",
  tenant_mismatch: "租户不匹配",
  user_missing: "用户不存在",
  user_disabled: "用户已停用",
  org_member_missing: "用户不在组织中",
  org_member_disabled: "组织成员关系已停用",
  team_missing: "团队不存在",
  team_disabled: "团队已停用",
  team_member_missing: "用户不在团队中",
  team_member_disabled: "团队成员关系已停用",
  project_missing: "项目不存在",
  project_disabled: "项目已停用",
  project_team_mismatch: "项目不属于该团队",
  agent_missing: "Agent 不存在",
  agent_disabled: "Agent 已停用或已隔离",
  organization_team_mismatch: "团队不属于该组织",
  quota_exceeded: "配额超限",
  rate_limited: "触发限流",
  body_too_large: "请求体过大",
  unsupported_encoding: "不支持的压缩编码",
  decompression_ratio: "压缩比超限",
  body_read_failed: "读取请求体失败",
};

export function rejectionReasonText(reason: string): string {
  const key = String(reason || "").trim();
  if (!key) return "未知原因";
  const label = REJECTION_REASON_LABELS[key];
  return label ? label + "（" + key + "）" : key;
}

/** 费用估算文案：价格表没有该模型时明确写未计价，不显示 0 元。 */
export function costEstimateText(estimate: PlaygroundCostEstimate | null): string {
  if (!estimate) return "费用估算：模型暂无价格（未计价）";
  return "估算花费：" + formatMicrosAmount(estimate.estimated_cost_micros, estimate.currency) + "（按当前价格表估算）";
}
