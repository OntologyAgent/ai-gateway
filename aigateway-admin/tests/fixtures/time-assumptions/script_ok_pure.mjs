// 合法纯解析/格式化样例（check-*.mjs）：固定输入输出，不应命中 R1/R2/R4。
export function formatFixedDate(iso) {
  return new Date(iso).toISOString().slice(0, 10);
}

formatFixedDate("2026-12-15T08:00:00Z");
