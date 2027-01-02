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

test("revocableRows keeps active-status selected rows and ignores enabled flag; MAX_BATCH_OPS is 50", () => {
  // #251 C-1：批量只取展示状态「启用中」（status === "active"），不再按 enabled 过滤；
  // 已过期密钥在批量忽略，单把过期仍可吊销由 singleKeyRevoke 的行内/详情入口断言保留。
  const rows = [
    { id: "a", status: "active", enabled: true },
    { id: "b", status: "revoked", enabled: false },
    { id: "c", status: "active", enabled: false },
    { id: "d", status: "expired", enabled: true },
  ];
  assert.deepEqual(revocableRows(rows, new Set(["a", "b", "c", "d"])), [rows[0], rows[2]]);
  assert.deepEqual(revocableRows(rows, new Set(["b"])), []);
  assert.deepEqual(revocableRows(rows, new Set(["d"])), [], "批量忽略已过期（#251 C-1）");
  assert.equal(MAX_BATCH_OPS, 50);
});
