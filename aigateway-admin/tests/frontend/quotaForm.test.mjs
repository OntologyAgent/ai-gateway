import test from "node:test";
import assert from "node:assert/strict";

import {
  buildQuotaUpsertOp,
  emptyQuotaDraft,
  quotaAmountInput,
  quotaPolicyToDraft,
} from "../../src/lib/quotaForm.ts";

test("quotaAmountInput 与 quotaPolicyToDraft：微单位金额回填", () => {
  assert.equal(quotaAmountInput(null), "");
  assert.equal(quotaAmountInput(-1), "-1");
  assert.equal(quotaAmountInput(0), "0");
  assert.equal(quotaAmountInput(12_500_000), "12.5");
  assert.equal(quotaAmountInput(1), "0.000001");
  const draft = quotaPolicyToDraft(
    {
      scope_kind: "org",
      scope_id: "o1",
      period: "month",
      max_amount_micros: 2_500_000,
      max_tokens: 1000,
      max_requests: 0,
      rpm: null,
      tpm: -1,
      concurrency: 5,
      limit_mode: "hard",
      overage_action: "reject",
      reason: "限流",
      usage: { requests: 0, tokens: 0, spent_micros: 0, unpriced_tokens: 0 },
      used_percent: null,
    },
    "org",
    "o1",
  );
  assert.deepEqual(draft, {
    period: "month",
    maxRequests: "0",
    maxTokens: "1000",
    maxAmount: "2.5",
    rpm: "",
    tpm: "-1",
    concurrency: "5",
    limitMode: "hard",
    overageAction: "reject",
    reason: "限流",
  });
});

test("buildQuotaUpsertOp：空字段继承、-1 不限、0 禁止、金额换算微单位", () => {
  const result = buildQuotaUpsertOp("team", "tm1", {
    ...emptyQuotaDraft(),
    period: "day",
    maxRequests: "100",
    maxTokens: "",
    maxAmount: "12.5",
    rpm: "-1",
    concurrency: "0",
    limitMode: "hard",
    overageAction: "reject",
    reason: "  月度预算  ",
  });
  assert.equal(result.ok, true);
  if (!result.ok) return;
  assert.deepEqual(result.op, {
    op: "quota.upsert",
    scope_kind: "team",
    scope_id: "tm1",
    period: "day",
    limit_mode: "hard",
    overage_action: "reject",
    max_requests: 100,
    max_amount_micros: 12_500_000,
    rpm: -1,
    concurrency: 0,
    reason: "月度预算",
  });
  // 清空字段不出现在 op 里：整行替换时网关写成 NULL（继承上级）
  const cleared = buildQuotaUpsertOp("org", "o1", emptyQuotaDraft());
  assert.equal(cleared.ok, true);
  if (cleared.ok) assert.equal("max_requests" in cleared.op, false);
});

test("buildQuotaUpsertOp：非法数字、金额与理由给字段错误", () => {
  for (const [field, value, key] of [
    ["maxRequests", "1.5", "maxRequests"],
    ["maxTokens", "-2", "maxTokens"],
    ["rpm", "abc", "rpm"],
    ["tpm", "9007199254740992", "tpm"],
    ["concurrency", "-3", "concurrency"],
    ["maxAmount", "-2", "maxAmount"],
    ["maxAmount", "1.0000001", "maxAmount"],
    ["maxAmount", "abc", "maxAmount"],
  ]) {
    const result = buildQuotaUpsertOp("org", "o1", { ...emptyQuotaDraft(), [field]: value });
    assert.equal(result.ok, false, field);
    if (!result.ok) assert.ok(result.errors[key], field);
  }
  const longReason = buildQuotaUpsertOp("org", "o1", { ...emptyQuotaDraft(), reason: "x".repeat(257) });
  assert.equal(longReason.ok, false);
  if (!longReason.ok) assert.ok(longReason.errors.reason);
  const control = buildQuotaUpsertOp("org", "o1", { ...emptyQuotaDraft(), reason: "a\nb" });
  assert.equal(control.ok, false);
  if (!control.ok) assert.ok(control.errors.reason);
});
