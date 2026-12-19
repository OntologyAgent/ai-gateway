import test from "node:test";
import assert from "node:assert/strict";

import {
  addMonths,
  buildMonthGrid,
  combineLocalDateTime,
  formatLocalDate,
  formatLocalDateTime,
  formatRfc3339Utc,
  formatTimeZoneLabel,
  monthKey,
  monthLabel,
  parseRfc3339,
  parseYmd,
} from "../../src/lib/dateTimePicker.ts";

test("parseRfc3339 / formatRfc3339Utc：带时区与 Z 互转、非法值按空", () => {
  const utc = parseRfc3339("2026-12-18T15:04:05Z");
  assert.ok(utc);
  assert.equal(utc.toISOString(), "2026-12-18T15:04:05.000Z");
  const plus8 = parseRfc3339("2026-12-18T23:04:05+08:00");
  assert.ok(plus8);
  assert.equal(plus8.getTime(), utc.getTime());
  assert.equal(formatRfc3339Utc(new Date(utc)), "2026-12-18T15:04:05Z");
  assert.equal(parseRfc3339(""), null);
  assert.equal(parseRfc3339("not-a-time"), null);
});

test("本地展示与组合：保留本地时分秒规则", () => {
  const d = new Date(2026, 11, 18, 23, 4, 5);
  assert.equal(formatLocalDateTime(d), "2026-12-18 23:04");
  assert.equal(formatLocalDate(d), "2026-12-18");
  assert.match(formatTimeZoneLabel(d), /^UTC([+-]\d{2}:\d{2})?$/);
  const picked = combineLocalDateTime(d, 9, 30);
  assert.equal(picked.getFullYear(), 2026);
  assert.equal(picked.getMonth(), 11);
  assert.equal(picked.getDate(), 18);
  assert.equal(picked.getHours(), 9);
  assert.equal(picked.getMinutes(), 30);
  assert.equal(picked.getSeconds(), 0);
});

test("月历网格：6 周 42 天、周一开头、跨月与闰年", () => {
  const grid = buildMonthGrid(2026, 11);
  assert.equal(grid.length, 42);
  assert.equal(grid[0].date.getDay(), 1);
  assert.equal(formatLocalDate(grid[0].date), "2026-11-30");
  assert.equal(grid[0].inMonth, false);
  const dec1 = grid.find((item) => formatLocalDate(item.date) === "2026-12-01");
  assert.ok(dec1);
  assert.equal(dec1.inMonth, true);
  const dec31 = grid.find((item) => formatLocalDate(item.date) === "2026-12-31");
  assert.ok(dec31);
  assert.equal(dec31.inMonth, true);
  const leap = buildMonthGrid(2028, 1);
  assert.ok(leap.some((item) => formatLocalDate(item.date) === "2028-02-29" && item.inMonth));
  for (let i = 1; i < grid.length; i++) {
    assert.equal(grid[i].date.getTime() - grid[i - 1].date.getTime(), 86400000);
  }
});

test("parseYmd：本地日期解析、非法日期与格式边界", () => {
  const d = parseYmd("2026-12-18");
  assert.ok(d);
  assert.equal(d.getFullYear(), 2026);
  assert.equal(d.getMonth(), 11);
  assert.equal(d.getDate(), 18);
  assert.equal(formatLocalDate(d), "2026-12-18");
  assert.equal(formatLocalDate(parseYmd("2028-02-29")), "2028-02-29");
  assert.equal(parseYmd(""), null);
  assert.equal(parseYmd("2026-12-18T00:00:00Z"), null);
  assert.equal(parseYmd("2026-2-3"), null);
  assert.equal(parseYmd("2026-02-31"), null);
  assert.equal(parseYmd("2026-13-01"), null);
});

test("月份文案与翻月跨年", () => {
  assert.equal(monthKey(2026, 11), "2026-12");
  assert.equal(monthLabel(2026, 11), "2026年12月");
  assert.deepEqual(addMonths(2026, 11, 1), { year: 2027, month: 0 });
  assert.deepEqual(addMonths(2026, 0, -1), { year: 2025, month: 11 });
  assert.deepEqual(addMonths(2026, 0, 23), { year: 2027, month: 11 });
});
