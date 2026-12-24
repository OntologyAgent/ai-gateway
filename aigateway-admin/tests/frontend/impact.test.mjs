import test from "node:test";
import assert from "node:assert/strict";
import { confirmCardReady, describeModelImpact, isIdentityChange } from "../../src/lib/impact.ts";

const available = (patch = {}) => ({
  available: true,
  model_groups: [],
  organizations: [],
  ...patch,
});

test("isIdentityChange recognizes identity-store ops and rejects model ops", () => {
  assert.equal(isIdentityChange(["key.revoke", "org.member.upsert"]), true);
  assert.equal(isIdentityChange(["user.upsert", "team.member.upsert", "project.disable", "agent.enable"]), true);
  assert.equal(isIdentityChange(["endpoint.upsert"]), false);
  assert.equal(isIdentityChange(["key.revoke", "endpoint.upsert"]), false);
  assert.equal(isIdentityChange([]), false);
});

test("describeModelImpact explains identity changes instead of saying no matching models", () => {
  for (const op of ["user.upsert", "team.upsert", "project.disable", "agent.upsert", "team.member.upsert"]) {
    const line = describeModelImpact(available(), [{ op }]);
    assert.match(line, /不涉及（这份变更动的是身份库/, op);
  }
  assert.match(describeModelImpact(available({ key_ops: [] }), [{ op: "key.revoke" }]), /身份库/);
  assert.match(describeModelImpact(available({ subjects: 1 }), [{ op: "org.disable" }]), /身份库/);
});

test("describeModelImpact stays empty when unavailable or nothing is known", () => {
  assert.equal(describeModelImpact(undefined, [{ op: "user.upsert" }]), "");
  assert.equal(describeModelImpact(available({ available: false }), [{ op: "user.upsert" }]), "");
});

test("describeModelImpact keeps model and non-model explanatory branches", () => {
  assert.equal(
    describeModelImpact(available({ model_groups: ["m-alpha", "m-beta"] }), [{ op: "endpoint.upsert" }]),
    "m-alpha、m-beta",
  );
  assert.match(describeModelImpact(available(), [{ op: "endpoint.disable" }]), /没有匹配的模型组/);
  assert.match(describeModelImpact(available(), [{ op: "price.publish" }]), /价格表/);
  assert.match(describeModelImpact(available(), [{ op: "setting.upsert" }]), /统计设置/);
  assert.match(describeModelImpact(available(), [{ op: "dictionary.upsert" }]), /归属字典/);
  assert.match(describeModelImpact(available(), [{ op: "billing_plan.publish" }]), /订阅套餐/);
});

test("confirmCardReady 要求确认卡三项齐备（what / model / reload）", () => {
  assert.equal(confirmCardReady("1 条——修改接入方 p1", "m-alpha", "不需要重载"), true);
  assert.equal(confirmCardReady("", "m-alpha", "不需要重载"), false);
  assert.equal(confirmCardReady("1 条——修改接入方 p1", "没有匹配的模型组", "需要，应用后会自动重载"), true);
  assert.equal(confirmCardReady("1 条——修改接入方 p1", "", "不需要重载"), false);
  assert.equal(confirmCardReady("1 条——修改接入方 p1", "m-alpha", ""), false);
});
