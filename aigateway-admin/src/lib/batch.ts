/** 列表批量选择的纯函数：页面共用单选 / 全选 / 取选中行，方便写单测。 */

export function toggleSelection(
  current: ReadonlySet<string>,
  id: string,
  checked?: boolean,
): Set<string> {
  const next = new Set(current);
  const want = checked ?? !next.has(id);
  if (want) next.add(id);
  else next.delete(id);
  return next;
}

export function toggleAllSelection(
  current: ReadonlySet<string>,
  ids: readonly string[],
  checked: boolean,
): Set<string> {
  const next = new Set(current);
  for (const id of ids) {
    if (checked) next.add(id);
    else next.delete(id);
  }
  return next;
}

export function selectedRows<T extends { id: string }>(
  rows: readonly T[],
  selected: ReadonlySet<string>,
): T[] {
  return rows.filter((row) => selected.has(row.id));
}

/** 一份变更文档最多 50 条操作（服务端 /api/change/plan 同口径）。 */
export const MAX_BATCH_OPS = 50;

export type BatchRevokeIgnoredReason = "revoked" | "blocked" | "expired" | "unavailable";

export type BatchRevokeIgnoredCounts = Record<BatchRevokeIgnoredReason, number>;

export type BatchRevokeSummary<T> = {
  selected: number;
  revocable: T[];
  ignored: number;
  ignoredByReason: BatchRevokeIgnoredCounts;
};

export type BatchRevokeTexts = {
  bar: string;
  note: string | null;
  confirmTitle: string | null;
  showAction: boolean;
  disabled: boolean;
};

/** 批量吊销只取展示状态「启用中」的行；已吊销、已封禁、已过期与停用链行不再发 key.revoke。 */
export function revocableRows<T extends { id: string; status?: string }>(
  rows: readonly T[],
  selected: ReadonlySet<string>,
): T[] {
  return selectedRows(rows, selected).filter((row) => row.status === "active");
}

function ignoredReasonOf(status: string | undefined): BatchRevokeIgnoredReason {
  if (status === "revoked") return "revoked";
  if (status === "blocked") return "blocked";
  if (status === "expired" || status === "expiry_invalid") return "expired";
  return "unavailable";
}

/** 统计已选 / 可吊销 / 忽略与四类忽略数量；allowed 为假的行（范围外）归「其他不可用」。 */
export function summarizeBatchRevoke<T extends { id: string; status?: string }>(
  rows: readonly T[],
  selected: ReadonlySet<string>,
  allowed?: (row: T) => boolean,
): BatchRevokeSummary<T> {
  const picked = selectedRows(rows, selected);
  const revocable: T[] = [];
  const ignoredByReason: BatchRevokeIgnoredCounts = { revoked: 0, blocked: 0, expired: 0, unavailable: 0 };
  for (const row of picked) {
    if (row.status === "active" && (!allowed || allowed(row))) {
      revocable.push(row);
      continue;
    }
    const reason = row.status === "active" ? "unavailable" : ignoredReasonOf(row.status);
    ignoredByReason[reason] += 1;
  }
  return {
    selected: picked.length,
    revocable,
    ignored: picked.length - revocable.length,
    ignoredByReason,
  };
}

/** 批量吊销的用户文案：批量条统计、N=0/超限提示、确认卡标题与按钮状态。 */
export function batchRevokeTexts<T>(summary: BatchRevokeSummary<T>): BatchRevokeTexts {
  const { selected, ignored, ignoredByReason } = summary;
  const revocableCount = summary.revocable.length;
  const overLimit = revocableCount > MAX_BATCH_OPS;
  const breakdown = ignored > 0
    ? `（已吊销 ${ignoredByReason.revoked}、已封禁 ${ignoredByReason.blocked}、已过期/到期时间无效 ${ignoredByReason.expired}、其他不可用 ${ignoredByReason.unavailable}）`
    : "";
  const bar = `已选 ${selected} 项 · 实际可吊销 ${revocableCount} 把启用中 · 已忽略 ${ignored} 把${breakdown}`;
  const note = overLimit
    ? `启用中已选 ${revocableCount} 把，单次最多吊销 ${MAX_BATCH_OPS} 把，请分批操作`
    : revocableCount === 0 && selected > 0
      ? "所选密钥中没有启用中的密钥，无需吊销"
      : null;
  return {
    bar,
    note,
    confirmTitle: revocableCount > 0 && !overLimit ? `一次确认变更多条吊销：${revocableCount} 把密钥` : null,
    showAction: revocableCount > 0,
    disabled: revocableCount === 0 || overLimit,
  };
}
