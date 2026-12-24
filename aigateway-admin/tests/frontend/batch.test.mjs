import test from "node:test";
import assert from "node:assert/strict";
import { toggleSelection, toggleAllSelection, selectedRows, revocableRows, MAX_BATCH_OPS } from "../../src/lib/batch.ts";

test("toggleSelection adds/removes and honors explicit checked", () => {
  let s = toggleSelection(new Set(), "a");
  assert.deepEqual([...s], ["a"]);
  s = toggleSelection(s, "b", true);
  assert.deepEqual([...s].sort(), ["a", "b"]);
  s = toggleSelection(s, "a", false);
  assert.deepEqual([...s], ["b"]);
  s = toggleSelection(s, "b");
  assert.equal(s.size, 0);
});

test("toggleAllSelection selects and clears only given ids", () => {
  const start = new Set(["x"]);
  const all = toggleAllSelection(start, ["a", "b"], true);
  assert.deepEqual([...all].sort(), ["a", "b", "x"]);
  const cleared = toggleAllSelection(all, ["a", "b"], false);
  assert.deepEqual([...cleared], ["x"]);
  assert.deepEqual([...start], ["x"], "不改原集合");
});

test("selectedRows keeps original order and ignores stale ids", () => {
  const rows = [{ id: "a" }, { id: "b" }, { id: "c" }];
  assert.deepEqual(selectedRows(rows, new Set(["c", "a", "gone"])), [{ id: "a" }, { id: "c" }]);
  assert.deepEqual(selectedRows(rows, new Set()), []);
});

test("revocableRows keeps enabled selected rows and MAX_BATCH_OPS is 50", () => {
  const rows = [
    { id: "a", enabled: true },
    { id: "b", enabled: false },
    { id: "c", enabled: true },
  ];
  assert.deepEqual(revocableRows(rows, new Set(["a", "b", "c"])), [rows[0], rows[2]]);
  assert.deepEqual(revocableRows(rows, new Set(["b"])), []);
  assert.equal(MAX_BATCH_OPS, 50);
});
