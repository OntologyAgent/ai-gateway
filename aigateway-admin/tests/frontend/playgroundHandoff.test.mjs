import test from "node:test";
import assert from "node:assert/strict";
import { setPlaygroundHandoffKey, takePlaygroundHandoffKey } from "../../src/lib/playgroundHandoff.ts";

test("签发卡到 Playground 的内存交接是一次性的", () => {
  assert.equal(takePlaygroundHandoffKey(), null);
  setPlaygroundHandoffKey("sk-once");
  assert.equal(takePlaygroundHandoffKey(), "sk-once");
  assert.equal(takePlaygroundHandoffKey(), null);
});
