/** 配额余量展示的纯函数：预计耗尽时间格式化（服务端已按周期速率估算，前端不自行外推）。 */

const EXHAUST_DIMENSION_LABEL: Record<string, string> = {
  requests: "请求",
  tokens: "令牌",
  spent_micros: "金额",
};

/** 预计耗尽时间：无值或非法时间显示「—」；合法值统一为 UTC `YYYY-MM-DD HH:mm UTC`（可带维度）。 */
export function quotaExhaustText(
  value: string | null | undefined,
  dimension?: string | null,
): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "—";
  const stamp = parsed.toISOString().slice(0, 16).replace("T", " ") + " UTC";
  const label = dimension ? EXHAUST_DIMENSION_LABEL[dimension] : "";
  return label ? stamp + " · " + label : stamp;
}

export function quotaExhaustDimensionText(dimension: string | null | undefined): string {
  if (!dimension) return "—";
  return EXHAUST_DIMENSION_LABEL[dimension] ?? dimension;
}
