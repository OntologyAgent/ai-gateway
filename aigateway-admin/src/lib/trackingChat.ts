/** 对话触发上游跟踪/单源重试的纯逻辑（不依赖 React/DOM/网络，供 chatFormOps 与 AgentPanel 共用）。 */

export const TRACKING_ID_RE = /^[a-z0-9_-]{1,64}$/;

export type TrackingRunOutcome = { type: "trackingRun"; providerId?: string; sourceId?: string };

export type TrackingRunValidation =
  | { ok: true; outcome: TrackingRunOutcome }
  | { ok: false; notice: string };

/** 把表单里的 provider_id / source_id 校验成 trackingRun 路由结果；两者都可留空（全量运行）。 */
export function buildTrackingRunOutcome(values: Record<string, string>): TrackingRunValidation {
  const providerId = String(values.provider_id ?? "").trim();
  const sourceId = String(values.source_id ?? "").trim();
  if (providerId && !TRACKING_ID_RE.test(providerId)) {
    return { ok: false, notice: "接入方编号非法：只允许小写字母、数字、- 和 _（1–64 位）" };
  }
  if (sourceId && !TRACKING_ID_RE.test(sourceId)) {
    return { ok: false, notice: "数据源编号非法：只允许小写字母、数字、- 和 _（1–64 位）" };
  }
  if (sourceId && !providerId) {
    return { ok: false, notice: "重试单个数据源时必须同时填写接入方编号" };
  }
  const outcome: TrackingRunOutcome = { type: "trackingRun" };
  if (providerId) outcome.providerId = providerId;
  if (sourceId) outcome.sourceId = sourceId;
  return { ok: true, outcome };
}

export function trackingRunTargetLabel(providerId?: string, sourceId?: string): string {
  if (providerId && sourceId) return `${providerId}/${sourceId}`;
  if (providerId) return providerId;
  return "全量跟踪";
}

/** 运行/重试接口返回结果 → 对话面板提示文案。 */
export function formatTrackingRunNotice(
  result: Record<string, unknown>,
  target: { providerId?: string; sourceId?: string } = {}
): string {
  const status = String(result.status ?? "");
  if (result.ok === false) {
    if (status === "busy") return "已有一个跟踪运行在进行中，请稍后再试。";
    const detail = String(result.error_summary || result.error || "").trim();
    return "跟踪运行失败：" + (detail || "未知原因");
  }
  const counts =
    "来源 " + String(result.source_count ?? 0) +
    " · 变化 " + String(result.changed_count ?? 0) +
    " · 失败 " + String(result.failed_count ?? 0) +
    " · 提案新建 " + String(result.proposals_created ?? 0) +
    " · 合并 " + String(result.proposals_merged ?? 0);
  if (target.providerId && target.sourceId) {
    return "重试完成：" + trackingRunTargetLabel(target.providerId, target.sourceId) + " · " + counts;
  }
  if (target.providerId) {
    return "运行完成（" + target.providerId + "）：" + counts;
  }
  return "运行完成：" + counts;
}
