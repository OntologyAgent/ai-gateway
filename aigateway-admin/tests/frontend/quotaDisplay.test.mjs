import test from "node:test";
import assert from "node:assert/strict";

import { quotaExhaustDimensionText, quotaExhaustText } from "../../src/lib/quotaDisplay.ts";

test("quotaExhaustText：无估算显示「—」，不自行外推", () => {
  for (const value of [null, undefined, "", "not-a-date"]) {
    assert.equal(quotaExhaustText(value, "requests"), "—");
  }
});

test("quotaExhaustText：UTC 时间与主要维度", () => {
  assert.equal(quotaExhaustText("2026-12-30T00:00:00Z", "requests"), "2026-12-30 00:00 UTC · 请求");
  assert.equal(quotaExhaustText("2026-12-15T12:30:45Z", "tokens"), "2026-12-15 12:30 UTC · 令牌");
  assert.equal(quotaExhaustText("2026-12-15T12:30:45Z", "spent_micros"), "2026-12-15 12:30 UTC · 金额");
  assert.equal(quotaExhaustText("2026-12-15T12:30:45Z", null), "2026-12-15 12:30 UTC");
  assert.equal(quotaExhaustText("2026-12-15T12:30:45Z", "custom"), "2026-12-15 12:30 UTC");
});

test("quotaExhaustDimensionText：维度文案", () => {
  assert.equal(quotaExhaustDimensionText("requests"), "请求");
  assert.equal(quotaExhaustDimensionText("tokens"), "令牌");
  assert.equal(quotaExhaustDimensionText("spent_micros"), "金额");
  assert.equal(quotaExhaustDimensionText(null), "—");
  assert.equal(quotaExhaustDimensionText("other"), "other");
});
