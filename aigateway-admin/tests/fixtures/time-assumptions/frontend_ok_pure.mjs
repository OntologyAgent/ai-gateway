// 合法纯解析/格式化样例：无真实时钟参与，输入输出都固定，不应命中 R1/R2/R4。
import assert from "node:assert/strict";
import test from "node:test";

test("fixed input format", () => {
  assert.equal(new Date("2026-12-15T08:00:00Z").toISOString().slice(0, 10), "2026-12-15");
});
