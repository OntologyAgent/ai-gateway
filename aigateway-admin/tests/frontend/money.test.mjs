import test from "node:test";
import assert from "node:assert/strict";

import { currencySymbol, formatMicrosAmount, microsToPriceInput, priceInputToMicros } from "../../src/lib/money.ts";

test("money：币种符号与微单位金额展示", () => {
  assert.equal(currencySymbol("CNY"), "¥");
  assert.equal(currencySymbol("USD"), "$");
  assert.equal(currencySymbol(null), "$");
  assert.equal(formatMicrosAmount(1_500_000, "CNY"), "¥1.5");
  assert.equal(formatMicrosAmount(1_234_567, "USD", 4), "$1.2346");
  assert.equal(formatMicrosAmount(0, "USD"), "$0");
});

test("money：单价输入文本与微单位互转", () => {
  assert.equal(microsToPriceInput(2_000_000), "2");
  assert.equal(microsToPriceInput(40_000), "0.04");
  assert.equal(microsToPriceInput(0), "0");
  assert.equal(microsToPriceInput(1_234_567), "1.234567");
  assert.equal(microsToPriceInput(null), "");
  assert.equal(microsToPriceInput(undefined), "");

  assert.deepEqual(priceInputToMicros("2"), { ok: true, value: 2_000_000 });
  assert.deepEqual(priceInputToMicros(" 0.04 "), { ok: true, value: 40_000 });
  assert.deepEqual(priceInputToMicros("0"), { ok: true, value: 0 });
  assert.deepEqual(priceInputToMicros("1.234567"), { ok: true, value: 1_234_567 });
  assert.deepEqual(priceInputToMicros("1000"), { ok: true, value: 1_000_000_000 });

  assert.deepEqual(priceInputToMicros(""), { ok: false, reason: "empty" });
  assert.deepEqual(priceInputToMicros("-1"), { ok: false, reason: "format" });
  assert.deepEqual(priceInputToMicros("1e3"), { ok: false, reason: "format" });
  assert.deepEqual(priceInputToMicros("abc"), { ok: false, reason: "format" });
  assert.deepEqual(priceInputToMicros(".5"), { ok: false, reason: "format" });
  assert.deepEqual(priceInputToMicros("1.0000001"), { ok: false, reason: "precision" });
  assert.deepEqual(priceInputToMicros("1000.000001"), { ok: false, reason: "range" });
  assert.deepEqual(priceInputToMicros("99999999999999999999"), { ok: false, reason: "range" });
});
