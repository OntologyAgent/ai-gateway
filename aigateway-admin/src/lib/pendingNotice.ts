/** 待重载页与侧栏的重载结果提示，纯函数便于单测。
 *
 * 结果提示只对它当时那一份快照有效：
 * - 成功：当前快照已同步且加载时间等于重载返回的 loaded_at；
 * - 失败：仍然待重载、库探测没失败、且库侧指纹仍是重载返回后第一次刷新到的那个。
 */
import type { GatewayState, Snapshot } from "./gateway";

export type ReloadOutcome =
  | { kind: "success"; loadedAt: string | null }
  | { kind: "failure"; reason: string; dbHash: string | null };

export type ReloadResult = { ok: true; loadedAt?: string | null } | { ok: false; detail: string };

export type BottomNotice = { tone: "ok" | "warn" | "plain" | "muted"; text: string };

export function outcomeFromReload(result: ReloadResult, snapshotAfter: GatewayState | null): ReloadOutcome {
  if (result.ok) return { kind: "success", loadedAt: result.loadedAt ?? null };
  const dbHash = snapshotAfter?.kind === "ok" ? snapshotAfter.snapshot.db_content_hash : null;
  return { kind: "failure", reason: result.detail, dbHash };
}

export function reloadDoneText(state: GatewayState | null, outcome: ReloadOutcome | null): string | null {
  if (!outcome || outcome.kind !== "success" || !outcome.loadedAt) return null;
  if (!state || state.kind !== "ok") return null;
  const snapshot = state.snapshot;
  if (!snapshot.registry_loaded || !snapshot.in_sync || snapshot.db_error) return null;
  if (snapshot.loaded_at !== outcome.loadedAt) return null;
  return `重载完成，网关已加载 ${snapshot.endpoint_count} 个接入点`;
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
  if (done) return { tone: "ok", text: done };
  if (snapshot && snapshot.registry_loaded && !snapshot.in_sync) {
    return { tone: "plain", text: "点「立即重载」让网关换新快照。重载失败会保留旧快照并报错，不会半途而废。" };
  }
  return { tone: "muted", text: "没有待重载的配置。改完配置后这一页会变成「待重载」。" };
}
