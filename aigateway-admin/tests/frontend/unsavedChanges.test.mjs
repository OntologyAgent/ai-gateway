import test from "node:test";
import assert from "node:assert/strict";

import { formValuesEqual, isFormDirty } from "../../src/lib/unsavedChanges.ts";

test("formValuesEqual：原始值、数组与嵌套对象按值比较", () => {
  assert.equal(formValuesEqual("a", "a"), true);
  assert.equal(formValuesEqual("a", "b"), false);
  assert.equal(formValuesEqual("1", 1), false);
  assert.equal(formValuesEqual(null, null), true);
  assert.equal(formValuesEqual(null, {}), false);
  assert.equal(formValuesEqual([1, ["a", { b: 2 }]], [1, ["a", { b: 2 }]]), true);
  assert.equal(formValuesEqual([1, 2], [2, 1]), false);
  assert.equal(formValuesEqual({ id: "a", nested: { ok: true } }, { nested: { ok: true }, id: "a" }), true);
  assert.equal(formValuesEqual({ id: "a", nested: { ok: true } }, { id: "a", nested: { ok: false } }), false);
});

test("formValuesEqual：键数量不同或一边缺键都算不同", () => {
  assert.equal(formValuesEqual({ a: 1, b: undefined }, { a: 1, b: undefined }), true);
  assert.equal(formValuesEqual({ a: 1, b: 2 }, { a: 1 }), false);
  assert.equal(formValuesEqual({ a: 1 }, { a: 1, b: 2 }), false);
  assert.equal(formValuesEqual({ a: 1 }, { b: 1 }), false);
});

test("isFormDirty：关闭或初值未就绪按未修改，打开且值不同才算修改", () => {
  const initial = { id: "a", name: "" };
  assert.equal(isFormDirty(false, initial, { id: "a", name: "改了" }), false);
  assert.equal(isFormDirty(true, null, { id: "a", name: "改了" }), false);
  assert.equal(isFormDirty(true, initial, { id: "a", name: "" }), false);
  assert.equal(isFormDirty(true, initial, { id: "a", name: "改了" }), true);
  assert.equal(isFormDirty(true, initial, null), true);
});
