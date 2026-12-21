import test from "node:test";
import assert from "node:assert/strict";
import { MODEL_NAME_MAX_CHARS, modelNameError } from "../../src/lib/formValidation.ts";

test("modelNameError：必填、去空白、128 边界与控制字符", () => {
  assert.equal(modelNameError("   ", "别名"), "别名必填");
  assert.equal(modelNameError(" deepseek-flash ", "实际模型"), undefined);
  assert.equal(modelNameError("a".repeat(MODEL_NAME_MAX_CHARS), "计价模型"), undefined);
  assert.equal(modelNameError("a".repeat(MODEL_NAME_MAX_CHARS + 1), "别名"), "别名最长 128 个字符");
  assert.equal(modelNameError("😀".repeat(MODEL_NAME_MAX_CHARS), "别名"), undefined);
  assert.equal(modelNameError("bad\u0000name", "别名"), "别名不能有控制字符");
  assert.equal(modelNameError("bad\u007fname", "实际模型"), "实际模型不能有控制字符");
});
