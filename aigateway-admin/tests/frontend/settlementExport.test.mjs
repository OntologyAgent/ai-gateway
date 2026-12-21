import test from "node:test";
import assert from "node:assert/strict";
import {
  EXPORT_FORMAT_LABELS,
  EXPORT_KIND_LABELS,
  buildSettlementOp,
  exportDoneText,
  exportRequestError,
  settlementGenerateError,
  shortDigest,
  statementDownloadRequest,
  statementTotalRows,
} from "../../src/lib/settlementExport.ts";

test("statementTotalRows：按币种排序并补零", () => {
  const rows = statementTotalRows({
    by_currency: {
      USD: { api_amount_micros: 2680, total_micros: 2680 },
      CNY: { subscription_amount_micros: 600000, adjustment_amount_micros: -25, total_micros: 599975 },
    },
  });
  assert.deepEqual(rows.map((row) => row.currency), ["CNY", "USD"]);
  assert.equal(rows[0].api_amount_micros, 0);
  assert.equal(rows[1].subscription_amount_micros, 0);
  assert.equal(statementTotalRows(null).length, 0);
});

test("settlementGenerateError：账期 / 组织 / 备注边界", () => {
  assert.equal(settlementGenerateError("2026-11", "o1", "对账"), undefined);
  assert.equal(settlementGenerateError("2026-13", "o1", ""), "账期格式应为 YYYY-MM");
  assert.equal(settlementGenerateError("2026-11", "  ", ""), "组织编号必填");
  assert.equal(settlementGenerateError("2026-11", "o1", "a".repeat(257)), "备注最长 256 个字");
  assert.equal(settlementGenerateError("2026-11", "o1", "😀".repeat(256)), undefined);
});

test("buildSettlementOp / statementDownloadRequest", () => {
  assert.deepEqual(buildSettlementOp("2026-11", " o1 ", " 对账 "), { op: "settlement.generate", period: "2026-11", org_id: "o1", note: "对账" });
  assert.deepEqual(buildSettlementOp("2026-11", "o1", " "), { op: "settlement.generate", period: "2026-11", org_id: "o1" });
  assert.deepEqual(statementDownloadRequest("st_1", "pdf"), { kind: "settlement_statement", format: "pdf", statement_id: "st_1" });
});

test("exportRequestError：类型 / 格式 / 账期", () => {
  assert.equal(exportRequestError({ kind: "usage_events", format: "csv", period: "2026-11" }), undefined);
  assert.equal(exportRequestError({ kind: "usage_events", format: "pdf", period: "2026-11" }), "导出格式只能是 CSV 或 Parquet");
  assert.equal(exportRequestError({ kind: "settlement_statement", format: "csv", period: "2026-11" }), "导出类型只能是用量事件明细或成本聚合行");
  assert.equal(exportRequestError({ kind: "cost_lines", format: "parquet", period: "bad" }), "账期格式应为 YYYY-MM");
});

test("shortDigest / exportDoneText / 标签", () => {
  assert.equal(shortDigest("abcdef1234567890", 12), "abcdef123456…");
  assert.equal(shortDigest("abc"), "abc");
  assert.equal(shortDigest(null), "—");
  assert.equal(exportDoneText({ rows: 5, truncated: false, filename: "a.csv" }), "已导出 a.csv（5 行）");
  assert.equal(exportDoneText({ rows: 2, truncated: true, filename: "a.csv" }), "已导出 a.csv（2 行，超出上限已截断）");
  assert.equal(EXPORT_KIND_LABELS.usage_events, "用量事件明细");
  assert.equal(EXPORT_FORMAT_LABELS.parquet, "Parquet");
});
