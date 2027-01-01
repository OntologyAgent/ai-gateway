// 时间假设检查器违规样例（回归脚本 check-*.mjs）：R1–R4。
import assert from "node:assert/strict";

const TODAY = new Date().toISOString().slice(0, 10); // r1-hit

export const expiryFixture = { expires_at: "2027-01-01T00:00:00Z" }; // r3-hit

export function fixedDateAssert() {
  const now = Date.now();
  assert.equal(new Date(now).toISOString().slice(0, 10), "2027-01-01"); // r2-hit
}

export function nearThresholdFixture() {
  return Date.now() + 1000; // r4-hit
}
export { TODAY };
