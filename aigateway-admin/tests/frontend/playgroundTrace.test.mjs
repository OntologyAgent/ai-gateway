import test from "node:test";
import assert from "node:assert/strict";
import { costEstimateText, rejectionReasonText } from "../../src/lib/playgroundTrace.ts";

test("被拒原因：已知原因给中文+稳定码，未知原因原样保留", () => {
  assert.equal(rejectionReasonText("quota_exceeded"), "配额超限（quota_exceeded）");
  assert.equal(rejectionReasonText("key_expired"), "密钥已过期（key_expired）");
  assert.equal(rejectionReasonText("unknown_key"), "密钥不存在或无效（unknown_key）");
  assert.equal(rejectionReasonText("custom_reason"), "custom_reason");
  assert.equal(rejectionReasonText(""), "未知原因");
});

test("费用估算文案：按币种格式化，无价格明确标未计价", () => {
  assert.equal(
    costEstimateText({ estimated_cost_micros: 30, currency: "USD" }),
    "估算花费：$0.00003（按当前价格表估算）",
  );
  assert.equal(
    costEstimateText({ estimated_cost_micros: 1500000, currency: "CNY" }),
    "估算花费：¥1.5（按当前价格表估算）",
  );
  assert.equal(costEstimateText(null), "费用估算：模型暂无价格（未计价）");
});

test("被拒原因：已吊销/封禁密钥给出中文说明与稳定码", () => {
  assert.equal(rejectionReasonText("key_disabled"), "密钥已吊销或停用（key_disabled）");
  assert.equal(rejectionReasonText("key_blocked"), "密钥已封禁（key_blocked）");
});
