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

/** 批量吊销只挑仍启用的行；已吊销行不再发 key.revoke。 */
export function revocableRows<T extends { id: string; enabled: boolean }>(
  rows: readonly T[],
  selected: ReadonlySet<string>,
): T[] {
  return selectedRows(rows, selected).filter((row) => row.enabled);
}
