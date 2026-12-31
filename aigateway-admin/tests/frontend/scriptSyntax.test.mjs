import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { collectMjsFiles, checkFiles } from "../../scripts/check-script-syntax.mjs";

const SCRIPTS_DIR = fileURLToPath(new URL("../../scripts", import.meta.url));

function withTempDir(fn) {
  const dir = mkdtempSync(path.join(os.tmpdir(), "agw-script-syntax-"));
  try {
    return fn(dir);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

test("脚本语法检查：合法的 .mjs 通过", () => {
  withTempDir((dir) => {
    writeFileSync(path.join(dir, "good.mjs"), "export const answer = 42;\n");
    const { checked, failures } = checkFiles(collectMjsFiles(dir));
    assert.equal(checked, 1);
    assert.deepEqual(failures, []);
  });
});

test("脚本语法检查：语法错误的 .mjs 判失败并给出文件与原因", () => {
  withTempDir((dir) => {
    writeFileSync(path.join(dir, "bad.mjs"), "const broken = ;\n");
    const { checked, failures } = checkFiles(collectMjsFiles(dir));
    assert.equal(checked, 1);
    assert.equal(failures.length, 1);
    assert.match(failures[0].file, /bad\.mjs$/);
    assert.match(failures[0].detail, /SyntaxError/);
  });
});

test("脚本语法检查：递归收集 scripts 下全部 .mjs，包含全部 check-*.mjs", () => {
  const collected = new Set(collectMjsFiles(SCRIPTS_DIR));
  const expected = readdirSync(SCRIPTS_DIR)
    .filter((name) => name.endsWith(".mjs"))
    .map((name) => path.join(SCRIPTS_DIR, name));
  const checkScripts = expected.filter((file) => path.basename(file).startsWith("check-"));
  assert.ok(checkScripts.length > 0);
  for (const file of expected) {
    assert.equal(collected.has(file), true, `未收集到 ${path.basename(file)}`);
  }
  assert.equal(collected.has(path.join(SCRIPTS_DIR, "check-script-syntax.mjs")), true);
});
