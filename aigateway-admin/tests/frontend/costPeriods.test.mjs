import test from "node:test";
import assert from "node:assert/strict";
import {
  currencyAmounts,
  currencyDeltas,
  diffCountsText,
  periodBoundsText,
  timezoneOffsetLabel,
  unpricedRatioText,
  unpricedReasonText,
} from "../../src/lib/costPeriods.ts";

test("timezoneOffsetLabel：正负偏移与分钟补零", () => {
  assert.equal(timezoneOffsetLabel(480), "UTC+08:00");
  assert.equal(timezoneOffsetLabel(-300), "UTC-05:00");
  assert.equal(timezoneOffsetLabel(0), "UTC+00:00");
  assert.equal(timezoneOffsetLabel(345), "UTC+05:45");
  assert.equal(timezoneOffsetLabel(Number.NaN), "UTC+00:00");
});

test("periodBoundsText：UTC 边界左闭右开，缺值显示横线", () => {
  assert.equal(
    periodBoundsText("2026-10-31T16:00:00Z", "2026-11-30T16:00:00Z"),
    "2026-10-31 16:00 UTC → 2026-11-30 16:00 UTC（左闭右开）",
  );
  assert.equal(periodBoundsText(null, "2026-11-30T16:00:00Z"), "—");
});

test("currencyAmounts：按币种排序、不跨币种相加", () => {
  const rows = currencyAmounts({
    by_currency: {
      USD: { amount_micros: 2680, calls: 3, tokens_in: 100, tokens_out: 50 },
      CNY: { amount_micros: 12000, calls: 2, tokens_in: 80, tokens_out: 20 },
    },
  });
  assert.deepEqual(rows.map((row) => row.currency), ["CNY", "USD"]);
  assert.equal(rows[1].amount_micros, 2680);
  assert.deepEqual(currencyAmounts(null), []);
});

test("unpricedRatioText / unpricedReasonText", () => {
  assert.equal(unpricedRatioText(0.0566), "5.7%");
  assert.equal(unpricedRatioText(null), "—");
  assert.equal(unpricedRatioText(undefined), "—");
  assert.equal(unpricedReasonText({ missing_price: 2, missing_tokens: 1, invalid_time: 0 }), "缺少价格 2 次；缺少令牌数 1 次");
});

test("currencyDeltas / diffCountsText", () => {
  const rows = currencyDeltas({
    by_currency: {
      USD: { amount_delta_micros: 1600, calls_delta: 0, tokens_delta: 0 },
      CNY: { amount_delta_micros: -500, calls_delta: -1, tokens_delta: -30 },
    },
  });
  assert.deepEqual(rows.map((row) => row.currency), ["CNY", "USD"]);
  assert.equal(rows[1].amount_delta_micros, 1600);
  assert.equal(diffCountsText({ added_lines: 1, removed_lines: 0, changed_lines: 2 }), "新增 1 行 · 消失 0 行 · 变更 2 行");
  assert.equal(diffCountsText(null), "—");
});
