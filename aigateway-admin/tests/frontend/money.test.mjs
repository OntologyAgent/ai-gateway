import test from "node:test";
import assert from "node:assert/strict";

import { currencySymbol, formatMicrosAmount } from "../../src/lib/money.ts";

test("money：币种符号与微单位金额展示", () => {
  assert.equal(currencySymbol("CNY"), "¥");
  assert.equal(currencySymbol("USD"), "$");
  assert.equal(currencySymbol(null), "$");
  assert.equal(formatMicrosAmount(1_500_000, "CNY"), "¥1.5");
  assert.equal(formatMicrosAmount(1_234_567, "USD", 4), "$1.2346");
  assert.equal(formatMicrosAmount(0, "USD"), "$0");
});
