/** 结算单与导出页的纯展示 / 校验规则（不依赖 React）。 */
import type { ExportRequest, StatementCurrencyTotal } from "./settlements";

export const EXPORT_KIND_LABELS: Record<string, string> = {
  usage_events: "用量事件明细",
  cost_lines: "成本聚合行",
  settlement_statement: "结算单",
};

export const EXPORT_FORMAT_LABELS: Record<string, string> = {
  csv: "CSV",
  parquet: "Parquet",
  pdf: "PDF",
};

export const EXPORT_KIND_OPTIONS: Array<{ value: "usage_events" | "cost_lines"; label: string; formats: Array<"csv" | "parquet"> }> = [
  { value: "usage_events", label: "用量事件明细", formats: ["csv", "parquet"] },
  { value: "cost_lines", label: "成本聚合行", formats: ["csv", "parquet"] },
];

export type CurrencyTotalRow = {
  currency: string;
  api_amount_micros: number;
  subscription_amount_micros: number;
  adjustment_amount_micros: number;
  total_micros: number;
};

/** 按币种排序列出结算单合计。 */
export function statementTotalRows(totals?: { by_currency?: Record<string, Partial<StatementCurrencyTotal>> } | null): CurrencyTotalRow[] {
  const byCurrency = totals?.by_currency;
  if (!byCurrency) return [];
  return Object.keys(byCurrency)
    .sort()
    .map((currency) => {
      const item = byCurrency[currency] ?? {};
      return {
        currency,
        api_amount_micros: Number(item.api_amount_micros ?? 0),
        subscription_amount_micros: Number(item.subscription_amount_micros ?? 0),
        adjustment_amount_micros: Number(item.adjustment_amount_micros ?? 0),
        total_micros: Number(item.total_micros ?? 0),
      };
    });
}

/** 生成校验：账期 YYYY-MM、组织必填、备注 ≤256 字。 */
export function settlementGenerateError(period: string, orgId: string, note: string): string | undefined {
  if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(period.trim())) return "账期格式应为 YYYY-MM";
  if (!orgId.trim()) return "组织编号必填";
  if (Array.from(note).length > 256) return "备注最长 256 个字";
  return undefined;
}

export function buildSettlementOp(period: string, orgId: string, note?: string): Record<string, unknown> {
  const op: Record<string, unknown> = { op: "settlement.generate", period: period.trim(), org_id: orgId.trim() };
  const trimmed = note?.trim();
  if (trimmed) op.note = trimmed;
  return op;
}

/** 结算单下载请求。 */
export function statementDownloadRequest(statementId: string, format: "csv" | "pdf"): ExportRequest {
  return { kind: "settlement_statement", format, statement_id: statementId };
}

/** 校验普通导出请求；通过返回 undefined。 */
export function exportRequestError(request: { kind: string; format: string; period?: string; org_id?: string }): string | undefined {
  if (request.kind !== "usage_events" && request.kind !== "cost_lines") return "导出类型只能是用量事件明细或成本聚合行";
  const allowed = ["csv", "parquet"];
  if (!allowed.includes(request.format)) return "导出格式只能是 CSV 或 Parquet";
  if (!/^\d{4}-(0[1-9]|1[0-2])$/.test((request.period ?? "").trim())) return "账期格式应为 YYYY-MM";
  return undefined;
}

/** 限制显示长度的摘要串（签名 / 哈希）。 */
export function shortDigest(value?: string | null, length = 12): string {
  if (!value) return "—";
  return value.length <= length ? value : value.slice(0, length) + "…";
}

/** 导出后提示文案。 */
export function exportDoneText(extract: { rows: number; truncated: boolean; filename: string }): string {
  return `已导出 ${extract.filename}（${extract.rows} 行${extract.truncated ? "，超出上限已截断" : ""}）`;
}
