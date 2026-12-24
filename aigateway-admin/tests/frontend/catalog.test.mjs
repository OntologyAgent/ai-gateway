import test from "node:test";
import assert from "node:assert/strict";

import { catalogPriceText, catalogStatusText, catalogTokenText } from "../../src/lib/catalog.ts";

test("catalogStatusText：上线/下线与未知值", () => {
  assert.equal(catalogStatusText("online"), "上线");
  assert.equal(catalogStatusText("offline"), "下线");
  assert.equal(catalogStatusText(""), "—");
  assert.equal(catalogStatusText(null), "—");
  assert.equal(catalogStatusText("pending"), "pending");
});

test("catalogPriceText：对外单价未定义时不伪造价格", () => {
  assert.equal(catalogPriceText(null), "暂未公开");
  assert.equal(catalogPriceText(undefined), "暂未公开");
  assert.equal(catalogPriceText(""), "暂未公开");
  assert.equal(catalogPriceText({}), "暂未公开");
  assert.equal(catalogPriceText(1.25), "1.25");
  assert.equal(catalogPriceText("按量"), "按量");
});

test("catalogTokenText：上下文/输出上限格式化与空值", () => {
  assert.equal(catalogTokenText(null), "—");
  assert.equal(catalogTokenText(undefined), "—");
  assert.equal(catalogTokenText(Number.NaN), "—");
  assert.equal(catalogTokenText(0), "0");
  assert.equal(catalogTokenText(64000), "64,000");
  assert.equal(catalogTokenText(1048576), "1,048,576");
  assert.equal(catalogTokenText(4096.9), "4,096");
});
