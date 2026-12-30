/** 待重载页与侧栏的重载结果提示，纯函数便于单测。
 *
 * 结果提示只对它当时那一份快照有效：
 * - 成功：当前快照已同步且加载时间等于重载返回的 loaded_at；
 * - 失败：仍然待重载、库探测没失败、且库侧指纹仍是重载返回后第一次刷新到的那个。
 */
import type { GatewayState, SkippedEndpoint, Snapshot } from "./gateway";

export type ReloadOutcome =
  | {
      kind: "success";
      loadedAt: string | null;
      endpointsCleared?: boolean;
      loadedEndpointCount?: number;
      skippedEndpoints?: SkippedEndpoint[];
    }
  | { kind: "failure"; reason: string; dbHash: string | null };

export type ReloadResult =
  | {
      ok: true;
      loadedAt?: string | null;
      endpointsCleared?: boolean;
      loadedEndpointCount?: number;
      skippedEndpoints?: SkippedEndpoint[];
    }
  | { ok: false; detail: string; errorBody?: Record<string, unknown> };

export type BottomNotice = { tone: "ok" | "warn" | "plain" | "muted"; text: string; details?: string[] };

export type EmptyEndpointsConfirm = { keptCount: number; text: string };

export function outcomeFromReload(result: ReloadResult, snapshotAfter: GatewayState | null): ReloadOutcome {
  if (result.ok) {
    const skippedEndpoints = Array.isArray(result.skippedEndpoints)
      ? result.skippedEndpoints.map((item) => ({
          endpointId: item.endpointId,
          reason: item.reason,
          reasonText: item.reasonText,
        }))
      : undefined;
    return {
      kind: "success",
      loadedAt: result.loadedAt ?? null,
      ...(result.endpointsCleared === true ? { endpointsCleared: true } : {}),
      ...(typeof result.loadedEndpointCount === "number"
        ? { loadedEndpointCount: result.loadedEndpointCount }
        : {}),
      ...(skippedEndpoints !== undefined ? { skippedEndpoints } : {}),
    };
  }
  const dbHash = snapshotAfter?.kind === "ok" ? snapshotAfter.snapshot.db_content_hash : null;
  return { kind: "failure", reason: result.detail, dbHash };
}

const skippedEndpointsOf = (outcome: ReloadOutcome | null): SkippedEndpoint[] =>
  outcome?.kind === "success" && Array.isArray(outcome.skippedEndpoints)
    ? outcome.skippedEndpoints
    : [];

/** #190：有跳过时的主句；X 取 loadedEndpointCount，不拿 endpoint_count 充当加载成功数。 */
function skippedDoneText(
  snapshot: Snapshot,
  outcome: Extract<ReloadOutcome, { kind: "success" }>,
  skipped: SkippedEndpoint[],
): string {
  const loaded =
    outcome.loadedEndpointCount ?? Math.max(snapshot.endpoint_count - skipped.length, 0);
  if (loaded === 0) {
    return `重载完成，网关已加载 0 个接入点；全部 ${skipped.length} 个启用接入点未加载（被跳过），本次没有启用接入点生效：`;
  }
  return `重载完成，网关已加载 ${loaded} 个接入点；${skipped.length} 个启用接入点未加载（被跳过）：`;
}

export function reloadDoneText(state: GatewayState | null, outcome: ReloadOutcome | null): string | null {
  if (!outcome || outcome.kind !== "success" || !outcome.loadedAt) return null;
  if (!state || state.kind !== "ok") return null;
  const snapshot = state.snapshot;
  if (!snapshot.registry_loaded || !snapshot.in_sync || snapshot.db_error) return null;
  if (snapshot.loaded_at !== outcome.loadedAt) return null;
  if (outcome.endpointsCleared) {
    return "重载完成，网关已加载 0 个启用接入点；后续模型请求会退到单上游兜底。";
  }
  const skipped = skippedEndpointsOf(outcome);
  if (skipped.length > 0) return skippedDoneText(snapshot, outcome, skipped);
  return `重载完成，网关已加载 ${snapshot.endpoint_count} 个接入点`;
}

const emptyEndpointsConfirmText = (keptCount: number): string =>
  `库里的启用接入点已是 0 个，当前加载 ${keptCount} 个；继续会加载 0 个启用接入点，之后所有模型请求会退到单上游兜底，登记里的选路、协议和凭证配置不再生效；取消则保持当前快照和线路`;

/** #188：点「立即重载」前或网关返回 409 时，判断是否需要弹出清空启用接入点的确认框。 */
export function emptyEndpointsConfirm(
  state: GatewayState | null,
  gatewayError?: unknown,
): EmptyEndpointsConfirm | null {
  if (gatewayError && typeof gatewayError === "object") {
    const error = gatewayError as Record<string, unknown>;
    if (error.error !== "empty_endpoints_confirmation_required") return null;
    const kept = error.kept_endpoint_count;
    if (typeof kept === "number" && Number.isFinite(kept) && kept > 0) {
      return { keptCount: kept, text: emptyEndpointsConfirmText(kept) };
    }
    return null;
  }
  if (!state || state.kind !== "ok") return null;
  const snapshot = state.snapshot;
  if (!snapshot.registry_loaded || snapshot.db_error) return null;
  if (snapshot.endpoint_count > 0 && snapshot.db_endpoint_count === 0) {
    return { keptCount: snapshot.endpoint_count, text: emptyEndpointsConfirmText(snapshot.endpoint_count) };
  }
  return null;
}

export function activeReloadFailure(state: GatewayState | null, outcome: ReloadOutcome | null): string | null {
  if (!outcome || outcome.kind !== "failure") return null;
  if (!state || state.kind !== "ok") return null;
  const snapshot = state.snapshot;
  if (!snapshot.registry_loaded || snapshot.in_sync || snapshot.db_error) return null;
  if (outcome.dbHash === null || snapshot.db_content_hash !== outcome.dbHash) return null;
  return outcome.reason;
}

export function dbErrorText(snapshot: Pick<Snapshot, "db_error" | "db_error_text"> | null | undefined): string {
  return snapshot?.db_error_text ?? snapshot?.db_error ?? "";
}

const CATEGORY_NAMES: ReadonlyArray<readonly [string, string]> = [
  ["endpoints", "接入点或接入方（含凭证来源）"],
  ["model_groups", "模型组"],
  ["quotas", "配额策略"],
  ["routing", "选路策略"],
  ["timing", "超时重试"],
  ["circuit", "熔断阈值"],
  ["usage_timezone", "统计时区"],
  ["mcp", "MCP 桥接治理"],
];

const PENDING_REASON_TAIL = "有改动，网关还在用启动或上次重载时读进来的快照";

/** #186：由 changed_categories 生成待重载原因句；不认识或缺失的类别退回通用原因句，不回显未知内容。 */
export function pendingReason(changed_categories: readonly string[] | null | undefined): string {
  const present = new Set(Array.isArray(changed_categories) ? changed_categories : []);
  const names = CATEGORY_NAMES.filter(([key]) => present.has(key)).map(([, name]) => name);
  if (names.length === 0) return `库里的配置${PENDING_REASON_TAIL}`;
  return `库里的「${names.join("、")}」${PENDING_REASON_TAIL}`;
}

export function pendingNotice(state: GatewayState | null, outcome: ReloadOutcome | null): BottomNotice {
  if (state?.kind === "disabled") {
    return { tone: "warn", text: "网关管理接口没开：需要 GATEWAY_ADMIN_TOKEN 与登记库都配置好。" };
  }
  if (state?.kind === "unreachable") {
    return { tone: "warn", text: state.detail };
  }
  const snapshot = state?.kind === "ok" ? state.snapshot : null;
  if (snapshot?.db_error) {
    return {
      tone: "warn",
      text: "先修好库（看上面「内容哈希」一行的悬停提示），再重载。重载失败会保留旧快照，不会半途而废。",
    };
  }
  const failure = activeReloadFailure(state, outcome);
  if (failure) {
    return { tone: "warn", text: `重载失败：${failure}。网关仍在用旧快照。` };
  }
  const done = reloadDoneText(state, outcome);
  if (done) {
    const skipped = skippedEndpointsOf(outcome);
    if (outcome?.kind === "success" && !outcome.endpointsCleared && skipped.length > 0) {
      return { tone: "warn", text: done, details: skipped.map((item) => item.reasonText) };
    }
    return { tone: "ok", text: done };
  }
  if (snapshot && snapshot.registry_loaded && !snapshot.in_sync) {
    return { tone: "plain", text: "点「立即重载」让网关换新快照。重载失败会保留旧快照并报错，不会半途而废。" };
  }
  return { tone: "muted", text: "没有待重载的配置。改完配置后这一页会变成「待重载」。" };
}
